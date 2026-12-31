"""One explicitly provisioned Windows account. No credentials from the host application."""
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pywintypes
import win32crypt
from jsonschema import Draft202012Validator
from win32com.shell import shell, shellcon

from .adapter import Adapter, MediaMap
from .common import Fault, canonical, digest, segment
from .files import _stream, pinned, pinned_directory
from .journal import Journal
from .policy import ACCOUNT_MAX, OPERATIONS
from .service import Service
from .transport import HTTPTransport, JSON_LIMIT, parse_json

SCHEMA_KEYS = frozenset("$schema type properties required additionalProperties items minItems maxItems uniqueItems "
                        "minimum maximum multipleOf exclusiveMinimum exclusiveMaximum enum const default minLength "
                        "maxLength pattern oneOf anyOf allOf title description examples".split())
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


def _official(source):
    if not isinstance(source, str) or not re.fullmatch(r"https://(?:[a-z0-9-]+\.)*brutal\.ai/[a-zA-Z0-9/_\-.]+", source):
        raise ValueError
    return source


def _slots(value):
    if type(value) is not int or not 1 <= value <= ACCOUNT_MAX:
        raise ValueError
    return value


def _check_schema(node, *, root=False, ref_field=None, allow_default=False):
    if not isinstance(node, dict) or node.keys() - SCHEMA_KEYS:
        raise ValueError
    if "$schema" in node and node["$schema"] != "https://json-schema.org/draft/2020-12/schema":
        raise ValueError
    if "default" in node and not allow_default:
        raise ValueError
    branches = [child for key in ("oneOf", "anyOf", "allOf") for child in node.get(key, ())]
    declared = node.get("type")
    types = declared if isinstance(declared, list) else [declared] if "type" in node else []
    if not types:
        # Untyped constraints alone accept arbitrary objects and arrays; only finite
        # scalar choices or an independently checked composition bound that domain.
        literals = node.get("enum", []) + ([node["const"]] if "const" in node else [])
        if not (literals or branches) or any(isinstance(value, (dict, list)) for value in literals):
            raise ValueError
    if "object" in types:
        if node.get("additionalProperties") is not False:
            raise ValueError
        for name, child in node.get("properties", {}).items():
            if (not segment(name) or re.search(r"(?:url|uri|callback|webhook|path)", name, re.I)
                    and not (root and name == ref_field)):
                raise ValueError
            _check_schema(child, allow_default=root and name not in ("prompt", ref_field))
    elif node.keys() & {"properties", "required", "additionalProperties"}:
        raise ValueError
    if "array" in types:
        _check_schema(node["items"])
    elif "items" in node:
        raise ValueError
    for child in branches:
        _check_schema(child)


def _model_schema_properties(schema, ref_field):
    _check_schema(schema, root=True, ref_field=ref_field)
    props = schema["properties"]
    if (schema.get("type") != "object" or "prompt" not in schema.get("required", [])
            or props["prompt"].get("type") != "string" or ref_field and ref_field not in props):
        raise ValueError
    Draft202012Validator.check_schema(schema)
    return props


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
            if (not segment(row["version"]) or op not in KINDS or field not in (None, "image_url", "image_urls")
                    or type(minimum) is not int or type(maximum) is not int or not 0 <= minimum <= maximum <= 9
                    or (field is None) != (maximum == 0) or (field == "image_url") != (maximum == 1)
                    or op == "image.generate" and field is not None or op == "image.edit" and not 1 <= minimum <= maximum <= 3
                    or type(row["max_pixels"]) is not int or not 0 <= row["max_pixels"] <= 16_777_216):
                raise ValueError
            props = _model_schema_properties(schema, field)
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
