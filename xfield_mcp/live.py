"""One explicitly provisioned Windows account. No credentials from the host application."""
import ctypes
import os
import re
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pywintypes
import win32crypt
import win32event
import win32file
from winerror import ERROR_FILE_NOT_FOUND
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from win32com.shell import shell, shellcon

from .adapter import BLOCKED_INPUTS, CHARACTER_SWAP, EXTENDED_IMAGE_EDITS, Adapter, MediaMap, catalog_exclusions
from .common import Fault, canonical, digest, segment
from .files import (CREATE_NEW, DELETE, DIR, OPEN_EXISTING, OPEN_REPARSE, READ, REPARSE, SHARE_READ, WRITE,
                    _Rename, _set_info, _stream, pinned, pinned_directory)
from .journal import Journal
from .policy import ACCOUNT_MAX, OPERATIONS
from .service import Service
from .transport import HTTPTransport, JSON_LIMIT, parse_json

SCHEMA_ANNOTATIONS = frozenset({"title", "description", "examples"})
SCHEMA_BRANCHES = ("oneOf", "anyOf", "allOf")
SCHEMA_KEYS = SCHEMA_ANNOTATIONS | frozenset("$schema type properties required additionalProperties items prefixItems "
                        "minItems maxItems uniqueItems "
                        "minimum maximum multipleOf exclusiveMinimum exclusiveMaximum enum const default minLength "
                        "maxLength pattern oneOf anyOf allOf".split())
KINDS = dict(zip(OPERATIONS, ("image", "image", "video")))
MONEY = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,8})?")
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _offline_read(path, size=JSON_LIMIT):
    with pinned_directory(path.parent), pinned(path) as (handle, _), _stream(handle, "rb") as stream:
        data = stream.read(size + 1)
        if len(data) > size:
            raise ValueError
        return data


def _atomic_bytes(path, body):
    with pinned_directory(path.parent):
        temp = path.with_name(f".pending-{uuid4().hex}")
        try:
            with temp.open("xb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _rename_catalog(handle, path, *, replace):
    name = str(path).encode("utf-16-le")
    buf = ctypes.create_string_buffer(max(ctypes.sizeof(_Rename), _Rename.name.offset + len(name) + 2))
    info = _Rename.from_buffer(buf)
    info.replace, info.length = replace, len(name)
    ctypes.memmove(ctypes.addressof(buf) + _Rename.name.offset, name, len(name))
    if not _set_info(int(handle), win32file.FileRenameInfo, buf, len(buf)):
        raise ctypes.WinError(ctypes.get_last_error())


def _official(source):
    if not isinstance(source, str) or not re.fullmatch(r"https://(?:[a-z0-9-]+\.)*brutal\.ai/[a-zA-Z0-9/_\-.]+", source):
        raise ValueError
    return source


def _slots(value):
    if type(value) is not int or not 1 <= value <= ACCOUNT_MAX:
        raise ValueError
    return value


class UnsafeSchema(ValueError):
    """Active schema admits unsafe fields or depends on excluded input."""


def _check_keywords(node, allowed):
    if not isinstance(node, dict) or node.keys() - allowed:
        raise ValueError
    if "$schema" in node and node["$schema"] != "https://json-schema.org/draft/2020-12/schema":
        raise ValueError


def _check_schema(node, *, root=False, ref_fields=(), allow_default=False, check_required=False, close_catalog_objects=False):
    """Check and project schema nodes without modifying the source."""
    _check_keywords(node, SCHEMA_KEYS)
    if "default" in node and not allow_default:
        raise ValueError
    checked = dict(node)
    declared = node.get("type")
    types = declared if isinstance(declared, list) else [declared] if "type" in node else []
    literals = node.get("enum", []) + ([node["const"]] if "const" in node else [])
    if any(isinstance(value, dict) and value.keys() & BLOCKED_INPUTS for value in literals):
        raise UnsafeSchema
    if not types:
        # Untyped constraints alone accept arbitrary objects and arrays; only finite
        # scalar choices or an independently checked composition bound that domain.
        if (not (literals or any(node.get(key) for key in SCHEMA_BRANCHES))
                or any(isinstance(value, (dict, list)) for value in literals)):
            raise ValueError
    if "object" in types:
        if close_catalog_objects and not root and "properties" in node:
            checked.setdefault("additionalProperties", False)
        if checked.get("additionalProperties") is not False:
            raise UnsafeSchema
        properties = node.get("properties", {})
        required = set(node.get("required", ()))
        if (properties.keys() | required) & BLOCKED_INPUTS:
            raise UnsafeSchema
        if check_required and required - properties.keys():
            raise ValueError
        checked_properties = {}
        for name, child in properties.items():
            if (not segment(name) or re.search(r"(?:url|uri|callback|webhook|path)", name, re.I)
                    and not (root and name in ref_fields)):
                raise UnsafeSchema
            checked_properties[name] = _check_schema(child, allow_default=root and name != "prompt" and name not in ref_fields,
                                                     check_required=check_required, close_catalog_objects=close_catalog_objects)
        if "properties" in node:
            checked["properties"] = checked_properties
    elif node.keys() & {"properties", "required", "additionalProperties"}:
        raise ValueError
    if "array" in types:
        if "prefixItems" in node:
            prefix = node["prefixItems"]
            if (not isinstance(prefix, list) or not prefix or node.get("items", False) is not False
                    or not node.get("minItems") == node.get("maxItems") == len(prefix)):
                raise ValueError
            checked["prefixItems"] = [_check_schema(child, check_required=check_required, close_catalog_objects=close_catalog_objects)
                                      for child in prefix]
        else:
            checked["items"] = _check_schema(node["items"], check_required=check_required, close_catalog_objects=close_catalog_objects)
    elif node.keys() & {"items", "prefixItems"}:
        raise ValueError
    for key in SCHEMA_BRANCHES:
        if key in node:
            # Narrowing a oneOf branch can make a previously ambiguous instance valid.
            close = close_catalog_objects and not root and key != "oneOf"
            checked[key] = [_check_schema(child, check_required=check_required, close_catalog_objects=close) for child in node[key]]
    return checked


def _checked_model_schema(schema, ref_fields, *, check_required=False, require_prompt=True, close_catalog_objects=False):
    schema = _check_schema(schema, root=True, ref_fields=ref_fields, check_required=check_required,
                           close_catalog_objects=close_catalog_objects)
    props = schema["properties"]
    if (schema.get("type") != "object" or not props.keys() >= set(ref_fields)
            or require_prompt and ("prompt" not in schema.get("required", []) or props["prompt"].get("type") != "string")):
        raise ValueError
    Draft202012Validator.check_schema(schema)
    return schema


def _check_excluded(node):
    # Never resolve a reference or infer which branch would supply a default.
    _check_keywords(node, SCHEMA_KEYS.difference(SCHEMA_BRANCHES, {"prefixItems"}) | {"format"})
    if node.get("default") not in (None, []):
        raise UnsafeSchema
    for child in node.get("properties", {}).values():
        _check_excluded(child)
    for key in ("items", "additionalProperties"):
        if isinstance(node.get(key), dict):
            _check_excluded(node[key])


def catalog_schema_profile(model, kind, schema, *, for_display=False):
    """Project unreachable fields and compare the active catalog as a closed local map."""
    try:
        props = schema.get("properties", {})
        if not isinstance(props, dict):
            raise ValueError
        excluded = props.keys() & catalog_exclusions(model)
        if set(schema.get("required", ())) & excluded:
            raise UnsafeSchema
        for name in excluded:
            spec = props[name]
            Draft202012Validator.check_schema(spec)
            _check_excluded(spec)
        active = dict(schema, properties={name: spec for name, spec in props.items() if name not in excluded}) if excluded else schema
        refs = props.keys() & {"image_url", "image_urls"}
        if len(refs) > 1:
            raise ValueError
        swap_video = model == CHARACTER_SWAP and kind == "video" and "video_url" in props
        if swap_video:
            refs.add("video_url")
        # The provider's video-to-video listing need not have our synthetic prompt.
        active = _checked_model_schema(active, refs, check_required=True, close_catalog_objects=True,
                                       require_prompt=not (for_display and swap_video))
        for ref in refs:
            node = props[ref]
            if ref == "image_urls":
                if node.get("type") != "array" or node["items"].get("type") != "string":
                    raise ValueError
            elif node.get("type") != "string":
                raise ValueError
    except UnsafeSchema:
        return None, [], "schema_unsafe"
    except (AttributeError, KeyError, OverflowError, RecursionError, TypeError, ValueError, SchemaError):
        return None, [], "schema_unsupported"
    return active, sorted(excluded), None


def schema_for_comparison(schema):
    """Omit annotations at schema nodes only; retain defaults, literals, and all constraints."""
    result = {key: value for key, value in schema.items() if key not in SCHEMA_ANNOTATIONS}
    if "properties" in result:
        result["properties"] = {name: schema_for_comparison(node) for name, node in result["properties"].items()}
    if isinstance(result.get("items"), dict):
        result["items"] = schema_for_comparison(result["items"])
    for key in (*SCHEMA_BRANCHES, "prefixItems"):
        if key in result:
            result[key] = [schema_for_comparison(node) for node in result[key]]
    return result


@dataclass(frozen=True)
class Contract:
    account: str
    slots: int
    access_until: int
    maps: dict
    allowed: frozenset
    hosts: frozenset
    version: str


def read_contract(raw):
    try:
        data = parse_json(raw)
        if (set(data) != {"revision", "account_id", "access_source", "access_until", "account_slots", "delivery_hosts", "allowed_models", "maps"}
                or not segment(data["revision"]) or not segment(data["account_id"])
                or type(data["access_until"]) is not int or data["access_until"] <= 0):
            raise ValueError
        _official(data["access_source"])
        hosts = data["delivery_hosts"]
        if not isinstance(hosts, list) or len(hosts) > 32 or any(not isinstance(host, str) or not DOMAIN.fullmatch(host)
                                                                 for host in hosts):
            raise ValueError
        allowed = data["allowed_models"]
        entries = data["maps"]
        if not isinstance(allowed, list) or not isinstance(entries, dict) or not 1 <= len(entries) <= 64 or not set(allowed) <= entries.keys():
            raise ValueError
        maps = {}
        for model, row in entries.items():
            if not segment(model) or not isinstance(row, dict) or set(row) != {
                    "version", "operation", "schema", "ref_field", "ref_min", "ref_max", "slots", "max_pixels", "tariff"}:
                raise ValueError
            op, schema, field, minimum, maximum = (row[k] for k in ("operation", "schema", "ref_field", "ref_min", "ref_max"))
            edit_max = 9 if model in EXTENDED_IMAGE_EDITS else 3
            if (not segment(row["version"]) or op not in KINDS or field not in (None, "image_url", "image_urls")
                    or type(minimum) is not int or type(maximum) is not int or not 0 <= minimum <= maximum <= 9
                    or (field is None) != (maximum == 0) or (field == "image_url") != (maximum == 1)
                    or op == "image.generate" and field is not None or op == "image.edit" and not 1 <= minimum <= maximum <= edit_max
                    or type(row["max_pixels"]) is not int or not 0 <= row["max_pixels"] <= 16_777_216):
                raise ValueError
            props = _checked_model_schema(schema, (field,) if field else ())["properties"]
            tariff = row["tariff"]
            if set(tariff) != {"version", "source", "currency", "expires_at", "unit", "rates"}:
                raise ValueError
            rates = tariff["rates"]
            if (not segment(tariff["version"]) or not re.fullmatch(r"[A-Z]{3}", tariff["currency"])
                    or type(tariff["expires_at"]) is not int or tariff["expires_at"] <= 0
                    or tariff["unit"] not in ("request", "second") or not isinstance(rates, dict) or len(rates) > 64
                    or any((label and not segment(label)) or not isinstance(value, str) or not MONEY.fullmatch(value) for label, value in rates.items())
                    or tariff["unit"] == "second" and not {"duration", "resolution"} <= props.keys()):
                raise ValueError
            maps[model] = MediaMap(KINDS[op], op, schema, field, minimum, maximum, tuple(sorted(rates.items())),
                                   tariff["unit"] == "second", tariff["version"], tariff["expires_at"],
                                   _official(tariff["source"]), tariff["currency"], row["version"], _slots(row["slots"]), row["max_pixels"])
        return Contract(data["account_id"], _slots(data["account_slots"]), data["access_until"], maps,
                        frozenset(allowed), frozenset(hosts), digest(raw))
    except Exception:
        raise Fault("UNVERIFIED_PROFILE", "Профиль не соответствует проверенному формату XField.") from None


class LiveConnection:
    def __init__(self, state, project):
        self.state, self.project = state, project
        try:
            with pinned_directory(project), pinned_directory(project / "inputs"), pinned_directory(project / "outputs"):
                binding = parse_json(_offline_read(state / "binding.json", 16384))
                if Path(binding["root"]) != project or not segment(binding["account"]):
                    raise ValueError
                self.account = binding["account"]
        except (OSError, ValueError, KeyError, TypeError):
            raise Fault("UNSAFE_ROOT", "Корень проекта не привязан к рабочему профилю.") from None
        self.context = digest(canonical(["xfield", "live", self.account, str(project).casefold()]))

    def contract(self):
        try:
            result = read_contract(_offline_read(self.state / "contract.json"))
        except (OSError, ValueError):
            raise Fault("UNVERIFIED_PROFILE", "Проверенный профиль XField недоступен.") from None
        if result.account != self.account:
            raise Fault("UNVERIFIED_PROFILE", "Профиль относится к другому аккаунту.")
        return result

    def import_contract(self, path):
        raw = _offline_read(path)
        if read_contract(raw).account != self.account:
            raise Fault("UNVERIFIED_PROFILE", "Нельзя заменить аккаунт действующего журнала.")
        _atomic_bytes(self.state / "contract.json", raw)

    def _blob(self):
        try:
            return _offline_read(self.state / "key.dpapi", 16384)
        except (OSError, ValueError):
            raise Fault("KEY_REQUIRED", "Введите выделенный ключ XField в локальном окне.") from None

    def _decrypt(self, blob):
        try:
            key = win32crypt.CryptUnprotectData(blob, self.context.encode("ascii"), None, None, 1)[1].decode("ascii")
            if not re.fullmatch(r"[!-~]{1,4096}", key):
                raise ValueError
            return key
        except (pywintypes.error, ValueError):
            raise Fault("KEY_REQUIRED", "Windows не открыла выделенный ключ XField.") from None

    def credential(self):
        return self._decrypt(self._blob())

    def save_key(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,4096}", key):
            raise Fault("INVALID_KEY", "Введите выделенный ключ без пробелов и переносов строк.")
        try:
            blob = win32crypt.CryptProtectData(key.encode("ascii"), "XField MCP",
                                               self.context.encode("ascii"), None, None, 1)
            _atomic_bytes(self.state / "key.dpapi", blob)
        except (pywintypes.error, OSError):
            raise Fault("KEY_STORAGE", "Не удалось сохранить ключ средствами Windows.") from None

    def check_ready(self, *, paid=False):
        contract = self.contract()
        if paid and (time.time() >= contract.access_until or not contract.hosts or not contract.allowed):
            raise Fault("UNVERIFIED_PROFILE", "Доступ аккаунта, список моделей или домены выдачи не подтверждены.")
        blob = self._blob()
        self._decrypt(blob)  # Fail before DNS, even for a corrupt or foreign key.
        return contract, digest(canonical([contract.version, digest(blob)]))


def state_path():
    return Path(shell.SHGetFolderPath(0, shellcon.CSIDL_LOCAL_APPDATA, 0, 0)) / "XField-MCP"


class CatalogConnection:
    """Current-user DPAPI storage for standalone read-only catalog checks."""

    _format = b"XFC1"
    _limit = 16384
    _key = re.compile(r"[!-~]{1,4096}")
    _amp_cache = Path("Packages", "com.ampcode.amp.windows_esf86pvatrydm", "LocalCache", "Local")

    def __init__(self):
        try:
            state = state_path()
            self._path = state.with_name(state.name + ".catalog.dpapi")
        except (OSError, pywintypes.error, ValueError):
            self._path = None
        self._context = digest(canonical(["xfield", "standalone-catalog", str(self._path).casefold()]))
        self._entropy = self._context.encode("ascii")

    @contextmanager
    def _hold(self, timeout=250):
        if self._path is None:
            raise Fault("CATALOG_STORAGE")
        try:
            mutex = win32event.CreateMutex(None, False, "Global\\XField-MCP-Catalog-" + self._context)
        except pywintypes.error:
            raise Fault("CATALOG_STORAGE") from None
        try:
            try:
                wait = win32event.WaitForSingleObject(mutex, timeout)
            except pywintypes.error:
                raise Fault("CATALOG_STORAGE") from None
            if wait == win32event.WAIT_TIMEOUT:
                raise Fault("CATALOG_BUSY")
            if wait not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
                raise Fault("CATALOG_STORAGE")
            try:
                yield
            finally:
                win32event.ReleaseMutex(mutex)
        finally:
            mutex.Close()

    def _status(self, state, evidence=b""):
        revision = digest(self._entropy + state.encode("ascii") + b"\0" + evidence)
        return dict(state=state, revision=revision)

    def _replace_blob(self, target, blob, *, missing):
        temp = target.with_name(f".pending-{uuid4().hex}")
        handle = win32file.CreateFile(str(temp), READ | WRITE | DELETE, 0, None, CREATE_NEW, OPEN_REPARSE, None)
        renamed = False
        try:
            info = win32file.GetFileInformationByHandle(handle)
            final = win32file.GetFinalPathNameByHandle(handle, 0)
            if info[0] & (DIR | REPARSE) or info[7] != 1 or not final.startswith("\\\\?\\"):
                raise OSError("unsafe catalog temporary file")
            actual = Path(final[4:])
            if actual != temp and not (missing and actual == temp.parent / self._amp_cache / temp.name):
                raise OSError("unexpected catalog temporary file path")
            with pinned_directory(actual.parent):
                with _stream(handle, "wb") as stream:
                    stream.write(blob)
                    stream.flush()
                    os.fsync(stream.fileno())
                _rename_catalog(handle, actual.with_name(target.name), replace=not missing)
                renamed = True
        finally:
            try:
                if not renamed:
                    # Discard only the file we created, never an unchecked path.
                    discard = ctypes.c_ubyte(1)
                    _set_info(int(handle), win32file.FileDispositionInfo, ctypes.byref(discard), ctypes.sizeof(discard))
            finally:
                handle.Close()

    @contextmanager
    def _open_leaf(self, parents):
        path = self._path
        parents.enter_context(pinned_directory(path.parent))
        try:
            # Ask Windows about the logical name; lstat need not see the virtualized leaf.
            handle = win32file.CreateFile(str(path), READ, SHARE_READ, None, OPEN_EXISTING, OPEN_REPARSE, None)
        except pywintypes.error as exc:
            if exc.winerror != ERROR_FILE_NOT_FOUND:
                raise
            yield path, None, None  # Never probe the package cache on a missing logical leaf.
            return
        try:
            info = win32file.GetFileInformationByHandle(handle)
            final = win32file.GetFinalPathNameByHandle(handle, 0)
            if info[0] & (DIR | REPARSE) or info[7] != 1 or not final.startswith("\\\\?\\"):
                raise OSError("unsafe catalog file handle")
            actual = Path(final[4:])
            if actual == path:
                yield path, handle, info
                return
            physical = path.parent / self._amp_cache / path.name
            if actual != physical:
                raise OSError("unexpected catalog file path")
            parents.enter_context(pinned_directory(physical.parent))
            with pinned(physical) as (verified, physical_info):
                # Compare volume serial and file index while both non-delete-shared handles are open.
                if (info[4], info[8:10]) != (physical_info[4], physical_info[8:10]):
                    raise OSError("catalog file identity mismatch")
                yield physical, verified, physical_info
        finally:
            handle.Close()

    def _snapshot(self, parents=None):
        with ExitStack() as local:
            try:
                with self._open_leaf(local if parents is None else parents) as (target, handle, info):
                    if handle is None:
                        return self._status("empty"), None, target
                    with _stream(handle, "rb") as stream:
                        blob = stream.read(self._limit + 1)
                    if len(blob) > self._limit:
                        evidence = canonical([info[3].isoformat(), *info[5:]]) + blob
                        return self._status("broken", evidence), None, target
            except (OSError, pywintypes.error):
                return self._status("unavailable"), None, None
        try:
            data = win32crypt.CryptUnprotectData(blob, self._entropy, None, None, 1)[1]
            key = data[20:].decode("ascii")
            if len(data) < 20 or not data.startswith(self._format) or key and not self._key.fullmatch(key):
                raise ValueError
        except (pywintypes.error, ValueError):
            return self._status("broken", blob), None, target
        return self._status("saved" if key else "empty", blob), key or None, target

    def status(self):
        try:
            with self._hold():
                return self._snapshot()[0]
        except Fault:
            return self._status("unavailable")

    def credential(self, revision):
        with self.hold_credential(revision) as key:
            return key

    @contextmanager
    def hold_credential(self, revision):
        with self._hold():
            status, key, _ = self._snapshot()
            if status["state"] == "unavailable":
                raise Fault("CATALOG_STORAGE")
            if status["revision"] != revision:
                raise Fault("CATALOG_CHANGED")
            if key is None:
                raise Fault("KEY_REQUIRED")
            yield key

    @contextmanager
    def guard_delivery(self, revision):
        # Keep the version pinned through publication on the authorized channel.
        with self._hold():
            status = self._snapshot()[0]
            if status["state"] == "unavailable":
                raise Fault("CATALOG_STORAGE")
            yield status["revision"] == revision

    def save_key(self, revision, key):
        if not isinstance(key, str) or not self._key.fullmatch(key):
            return "invalid", self.status()
        return self._update(revision, key)

    def delete_key(self, revision):
        return self._update(revision, "")

    def _update(self, revision, key):
        try:
            with self._hold(0), ExitStack() as parents:
                current, _, target = self._snapshot(parents)
                if current["state"] == "unavailable":
                    return "error", current
                if current["revision"] != revision:
                    return "changed", current
                try:
                    # An encrypted tombstone prevents an old empty revision from becoming valid again.
                    data = self._format + uuid4().bytes + key.encode("ascii")
                    blob = win32crypt.CryptProtectData(data, "XField Catalog", self._entropy, None, None, 1)
                    self._replace_blob(target, blob, missing=current == self._status("empty"))
                except (OSError, pywintypes.error):
                    return "error", self._snapshot()[0]
                observed = self._snapshot()[0]
                expected = self._status("saved" if key else "empty", blob)
                if observed != expected:
                    return "error", observed
                return ("saved" if key else "deleted"), observed
        except Fault as exc:
            return ("busy" if exc.code == "CATALOG_BUSY" else "error"), self.status()


def provision(state, project, source):
    raw = _offline_read(source)
    contract = read_contract(raw)
    with pinned_directory(project), pinned_directory(state.parent):
        # The sibling marker outlives a lost state directory. No automatic replacements.
        marker = state.with_suffix(".initialized")
        if state.exists() or marker.exists():
            raise Fault("PROFILE_EXISTS", "Рабочий профиль уже создан; сохраните общий журнал.")
        for name in ("inputs", "outputs"):
            (project / name).mkdir(exist_ok=True)
        with pinned_directory(project / "inputs"), pinned_directory(project / "outputs"):
            try:
                with marker.open("xb"):
                    pass
            except FileExistsError:
                raise Fault("PROFILE_EXISTS", "Рабочий профиль уже создан; сохраните общий журнал.") from None
            state.mkdir()
            _atomic_bytes(state / "binding.json", canonical(dict(root=str(project), account=contract.account)))
            _atomic_bytes(state / "contract.json", raw)
            connection = LiveConnection(state, project)
            Journal.initialize(state / "journal.sqlite3", connection.context)


def open_live(project, *, state=None, now=time.time):
    connection = LiveConnection(state or state_path(), project)
    journal = Journal(connection.state / "journal.sqlite3", connection.context, now)
    adapter = Adapter(HTTPTransport(connection.credential), {}, (), (), now, account_slots=0, connection=connection)
    return Service(adapter, journal, project, now, ("xfield", connection.account, "live"))
