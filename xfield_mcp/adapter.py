import base64
import re
import sqlite3
from copy import deepcopy
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_CEILING, localcontext
from threading import RLock
from typing import Callable, Iterable
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from .catalog import catalog_schema, inspect_price, price_candidates
from .common import Fault, bounded_json, canonical, digest, segment
from .files import IMAGE_FORMATS, INPUT_LIMIT
from .policy import ACCOUNT_MAX, DEFAULT_CURRENCY, MAX_UNITS, check_ceiling

ORIGIN = "https://xfield.cloud.brutal.ai/api/v1"
API_REVISION = "r2"
CATALOG_TTL = 300
DELIVERY_DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
CHARACTER_SWAP = "minimax-h3-character-swap"
EXTENDED_IMAGE_EDITS = frozenset({"seedream-5.5-edit", "wan-2.7-edit"})
LOCAL_MEDIA_FIELDS = frozenset({"image_url", "image_urls", "video_url"})
VIDEO_INPUT_SIMULATION_ONLY = "VIDEO_INPUT_SIMULATION_ONLY"
_CATALOG_EXCLUSIONS = frozenset({"webhook_url"})
_CHARACTER_MODELS = frozenset({"krea2-gonzalomo-v4-snapshot", "pinkcherry-1.8"})
BLOCKED_INPUTS = _CATALOG_EXCLUSIONS | {"character", "characters", "loras"}

# These are sending routes, not copies of provider schemas or price tables.
_IMAGE_SETTINGS = "image_size num_images"
_VIDEO_SETTINGS = "duration resolution"
_WAN_SETTINGS = _VIDEO_SETTINGS + " audio num_images"
_AUTO_ROUTES = {
    "krea2-gonzalomo-v4-snapshot": ("image.generate", None, _IMAGE_SETTINGS + " num_inference_steps guidance_scale realism_strength"),
    "qwen-image-edit-2511-nsfw": ("image.edit", "image_urls", _IMAGE_SETTINGS + " num_inference_steps guidance_scale lora_scale negative_prompt"),
    "seedream-5.5-edit": ("image.edit", "image_urls", _IMAGE_SETTINGS),
    "wan-2.7-edit": ("image.edit", "image_urls", _IMAGE_SETTINGS),
    "pinkcherry-1.8": ("video.generate", "image_url", _VIDEO_SETTINGS + " num_images negative_prompt negative_audio_prompt"),
    "minimax-h3-ref2va": ("video.generate", "image_urls", _VIDEO_SETTINGS),
    "wan-3.0-prime-uncensored": ("video.generate", "image_urls", _WAN_SETTINGS),
    "wan-3.0-prime-i2v-uncensored": ("video.generate", "image_url", _WAN_SETTINGS),
    "happywan-prime-pro-uncensored": ("video.generate", "image_urls", _WAN_SETTINGS),
}
AUTO_MODELS = {model: op.split(".")[0] for model, (op, _, _) in _AUTO_ROUTES.items()}
_INTEGER_FIELDS = {"seed", "num_images", "num_inference_steps", "width", "height"}
_NUMBER_FIELDS = {"duration", "guidance_scale", "realism_strength", "lora_scale"}
_NUMERIC_KEYS = {"minimum", "maximum", "multipleOf", "exclusiveMinimum", "exclusiveMaximum"}
_STRING_KEYS = {"minLength", "maxLength"}
_VALUE_KEYS = {"type", "enum", "const", "default"}
_CATALOG_OPTION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")


def catalog_exclusions(model):
    return BLOCKED_INPUTS if model in _CHARACTER_MODELS else _CATALOG_EXCLUSIONS


def duration_limits(model):
    return (4, 30) if model == CHARACTER_SWAP else (2, 15)


def video_input_disabled():
    return Fault(VIDEO_INPUT_SIMULATION_ONLY, "Локальный MP4 для H3 доступен только в имитации. "
                 "Формат передачи видео в XField не подтверждён.")


def delivery_target(url, *, external_only=False):
    try:
        if (not isinstance(url, str) or len(url) > 4096 or not re.fullmatch(r"[!-~]+", url)
                or "\\" in url or "#" in url):
            raise ValueError
        target = urlsplit(url)
        host = target.hostname
        if (target.scheme != "https" or not host or not DELIVERY_DOMAIN.fullmatch(host)
                or target.netloc.lower() not in (host, host + ":443") or not target.path.startswith("/")
                or external_only and (host == "home.arpa" or host.endswith((".localhost", ".local", ".home.arpa")))):
            raise ValueError
        return target
    except ValueError:
        raise Fault("UNSAFE_DELIVERY", "Адрес выдачи не разрешён.") from None


class CatalogServerError(ValueError):
    """A catalog GET returned HTTP 5xx."""


class InvalidCatalogReply(ValueError):
    """The response could not be decoded as a catalog."""


@dataclass(frozen=True)
class Request:
    method: str
    origin: str
    path: str
    body: bytes = b""


@dataclass(frozen=True)
class Reply:
    status: int
    data: object
    retry_after: float = 0


@dataclass(frozen=True)
class Download:
    status: int
    mime: str
    length: int | None
    chunks: Iterable[bytes]
    retry_after: float = 0
    close: Callable[[], None] = lambda: None


@dataclass(frozen=True)
class MediaMap:
    kind: str
    operation: str
    schema: dict
    ref_field: str | None = None
    ref_min: int = 0
    ref_max: int = 0
    rates: tuple = (("", "0.10"),)
    per_second: bool = False
    tariff_version: str = "synthetic-v1"
    tariff_expiry: float = 4102444800
    tariff_source: str = "synthetic"
    currency: str = "USD"
    version: str = "r1-map"
    slots: int = ACCOUNT_MAX
    max_pixels: int = 0

    def request_hash(self):
        # Legacy tariff fields remain readable, but aren't part of the request contract.
        return digest(canonical([self.kind, self.operation, self.schema, self.ref_field, self.ref_min,
                                 self.ref_max, self.version, self.slots, self.max_pixels]))


def _auto_literals(node):
    return [*node.get("enum", ()), *(node[key] for key in ("const", "default") if key in node)]


def _auto_scalar(name, node):
    declared = node.get("type")
    if name in ("image_size", "resolution"):
        values = _auto_literals(node)
        return (declared in (None, "string") and not node.keys() - _VALUE_KEYS - _STRING_KEYS
                and bool(node.keys() & {"enum", "const"})
                and all(isinstance(value, str) and _CATALOG_OPTION.fullmatch(value) for value in values))
    if name in _INTEGER_FIELDS or name in _NUMBER_FIELDS or name == "audio":
        types = ("integer",) if name in _INTEGER_FIELDS else ("integer", "number") if name in _NUMBER_FIELDS else ("boolean",)
        return (declared in types and not node.keys() - _VALUE_KEYS - (_NUMERIC_KEYS if name != "audio" else set())
                and all(Draft202012Validator.TYPE_CHECKER.is_type(value, declared) for value in _auto_literals(node)))
    # Free text has no provider-selected text, executable pattern, or structured value.
    return declared == "string" and not node.keys() - _STRING_KEYS - {"type", "default"} and node.get("default", "") == ""


def _auto_size(node):
    if _auto_scalar("image_size", node):
        return True

    def dimensions(shape):
        props = shape.get("properties", {})
        return (shape.get("type") == "object" and not shape.keys() - {"type", "properties", "required", "additionalProperties", "default"}
                and props.keys() == set(shape.get("required", ())) == {"width", "height"}
                and all(_auto_scalar(side, spec) for side, spec in props.items()))

    if dimensions(node):
        return True
    for union in ("anyOf", "oneOf"):
        branches = node.get(union, ())
        if len(branches) == 2 and not node.keys() - {union, "default"}:
            a, b = branches
            return (_auto_scalar("image_size", a) and dimensions(b) or _auto_scalar("image_size", b) and dimensions(a))
    return False


def automatic_map(model, kind, entry):
    """Build a temporary sending map from a recognized, closed catalog schema."""
    from .live import catalog_schema_profile, schema_for_comparison

    if (model not in AUTO_MODELS or AUTO_MODELS[model] != kind or not isinstance(entry, dict)
            or entry.get("id", model) != model or entry.get("kind", kind) != kind
            or entry.get("provider", "xfield") != "xfield" or entry.get("available", True) is not True):
        return None
    schema, _ = catalog_schema(entry)
    if schema is None:
        return None
    op, field, options = _AUTO_ROUTES[model]
    active, _, reason = catalog_schema_profile(model, kind, schema)
    if reason:
        return None
    active = deepcopy(schema_for_comparison(active))
    if active.keys() - {"$schema", "type", "properties", "required", "additionalProperties"}:
        return None  # No constraints spanning inputs or depending on an excluded field.
    props, required = active["properties"], active["required"]
    if ((props.keys() & LOCAL_MEDIA_FIELDS) != ({field} if field else set())
            or props.keys() - {"prompt", "seed", field, *options.split()}):
        return None
    active["required"] = sorted(required)
    for name, node in props.items():
        if name == field:
            continue
        if not (_auto_size(node) if name == "image_size" else _auto_scalar(name, node)):
            return None
        if "default" in node and not Draft202012Validator(node).is_valid(node["default"]):
            return None
    if "num_images" in props and not Draft202012Validator(props["num_images"]).is_valid(1):
        return None

    minimum = int(field in required or op == "image.edit")
    maximum = int(field is not None)
    if field:
        ref = props[field]
        item = ref
        if field == "image_urls":
            if ref.keys() - {"type", "items", "minItems", "maxItems", "uniqueItems"}:
                return None
            size = 3 if op == "image.edit" and model not in EXTENDED_IMAGE_EDITS else 9
            maximum = min(size, ref.get("maxItems", size))
            minimum = max(minimum, ref.get("minItems", 0)) if minimum else 0
            if not maximum or max(minimum, ref.get("minItems", 0)) > maximum:
                return None
            item = ref["items"]
        if (item.keys() - _STRING_KEYS - {"type", "pattern"}
                or item.get("pattern") not in (None, r"^data:image/(png|jpeg|webp);base64,")):
            return None  # References are always generated local data URIs, never taken from a default or enum.

    return MediaMap(kind, op, active, field, minimum, maximum, rates=(), tariff_version="", tariff_expiry=0,
                    tariff_source="catalog", version="automatic-v1", slots=ACCOUNT_MAX,
                    max_pixels=4_194_304 if kind == "image" else 0)


def _normalize_settings(value):
    # JSON Schema treats 20 and 20.0 as the same integer. The operation key must too.
    if isinstance(value, dict):
        return {key: _normalize_settings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_settings(item) for item in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


class CatalogQuoteChanged(Fault):
    """A different recognized quote was observed while a request was being compiled."""
    def __init__(self):
        super().__init__("PRICE_UNAVAILABLE", "Каталог не подтверждает доступную ставку.")


class Offers:
    """Session-local revisions shared by Manual and MCP, never a cache for authorizing a request."""
    def __init__(self):
        self.lock = RLock()
        self.versions = {}
        self.schemas = {}

    def observe(self, model, identity):
        with self.lock:
            previous, revision = self.versions.get(model, (None, 0))
            if identity != previous:
                self.versions[model] = identity, revision + 1

    def observe_schema(self, model, identity):
        with self.lock:
            previous, revision = self.schemas.get(model, (None, 0))
            if identity != previous:
                revision += 1
                self.schemas[model] = identity, revision
            return revision

    def fingerprint(self, model, mapping, expected=None):
        with self.lock:
            identity, revision = self.versions.get(model, (None, 0))
            if identity is None:
                raise Fault("PRICE_UNAVAILABLE", "Каталог не подтверждает доступную ставку.")
            if expected is not None and expected != identity:
                raise CatalogQuoteChanged()
            return digest(canonical([mapping.request_hash(), identity, revision]))


class Adapter:
    def __init__(self, transport, maps, allowed, delivery_hosts, now, *, account_slots=ACCOUNT_MAX, connection=None,
                 offers=None, automatic=False):
        self.transport, self.maps, self.allowed = transport, maps, frozenset(allowed)
        self.delivery_hosts, self.now = frozenset(delivery_hosts), now
        self.account_slots = account_slots
        self.connection = connection
        self.automatic = automatic
        self.connection_revision = ""
        self.cache = {}
        self.offers = offers or Offers()

    def refresh_connection(self, *, paid=False):
        if self.connection:
            profile, revision = self.connection.check_ready(paid=paid)
            if revision != self.connection_revision:
                self.maps, self.allowed, self.delivery_hosts = profile.maps, profile.allowed, profile.hosts
                self.automatic = getattr(profile, "automatic", False)
                self.account_slots = profile.slots
                self.connection_revision = revision
                self.cache.clear()
        return self.connection_revision

    def _request(self, method, path, *, before_send=None, on_retry_after=None):
        request = Request(method, ORIGIN, path)
        if self.connection:
            self.connection.check_ready()
        return self.transport.request(request, timeout=15, before_send=before_send, on_retry_after=on_retry_after)

    def _read_catalog(self, kind):
        try:
            items = self._fetch_catalog(kind)
        except (Fault, ValueError, OSError, sqlite3.Error):
            if self.automatic:
                with self.offers.lock:
                    for model, model_kind in AUTO_MODELS.items():
                        if model_kind == kind and model in self.allowed:
                            self.offers.observe_schema(model, None)
                            self.offers.observe(model, None)
            raise
        with self.offers.lock:
            if self.automatic:
                maps = {model: mapping for model, mapping in self.maps.items() if mapping.kind != kind}
                for model, model_kind in AUTO_MODELS.items():
                    if model_kind != kind:
                        continue
                    entry = items.get(model)
                    mapping = automatic_map(model, kind, entry)
                    permitted = model in self.allowed
                    identity = mapping.request_hash() if mapping and permitted else None
                    revision = self.offers.observe_schema(model, identity) if permitted else 0
                    if mapping:
                        # A -> B -> A is not an unchanged schema. Even Manual's independent
                        # reads advance this witness, without changing the owner's allowlist.
                        mapping = maps[model] = replace(mapping, version=f"{mapping.version}-{revision}")
                    if permitted:
                        price = self._catalog_price(mapping, entry) if mapping else None
                        self.offers.observe(model, (mapping.request_hash(), price.identity()) if price else None)
                self.maps = maps
            else:
                for model, mapping in self.maps.items():
                    if mapping.kind != kind:
                        continue
                    entry = items.get(model, {})
                    price = self._catalog_price(mapping, entry) if self._support(model, entry, kind)[0] else None
                    self.offers.observe(model, price.identity() if price else None)
        return items

    def _fetch_catalog(self, kind):
        if kind not in ("image", "video"):
            raise ValueError
        reply = self._request("GET", f"/models?kind={kind}")
        if not isinstance(reply, Reply):
            raise InvalidCatalogReply
        if reply.status in (401, 403):
            raise Fault("CHECK_ACCESS", "XField отклонил запрос каталога.", "Проверьте ключ и доступ аккаунта.")
        if type(reply.status) is int and 500 <= reply.status < 600:
            raise CatalogServerError
        if reply.status != 200:
            raise ValueError
        if not isinstance(reply.data, dict):
            raise InvalidCatalogReply
        records = reply.data.get("data")
        try:
            bounded_json(records, chars=96_000, nodes=8192)
        except ValueError:
            raise InvalidCatalogReply from None
        if not isinstance(records, list) or len(records) > 256:
            raise InvalidCatalogReply
        items = {}
        for row in records:
            if (not isinstance(row, dict) or not segment(row.get("id"))
                    or not self.automatic and row.get("kind", kind) != kind):
                raise InvalidCatalogReply
            if row["id"] in items:
                raise InvalidCatalogReply
            items[row["id"]] = deepcopy(row)
        return items

    def catalog(self, kind, *, fresh=False):
        # Fresh callers must verify with the provider, never with a prior snapshot.
        cached = None if fresh else self.cache.get(kind)
        now = self.now()
        stale = self.automatic or cached is None or not 0 <= now - cached[0] < CATALOG_TTL
        if stale:
            try:
                cached = self.cache[kind] = (now, self._read_catalog(kind))
                stale = False
            except Fault as fault:
                if fault.code == "CHECK_ACCESS":
                    self.cache.clear()
                raise
            except (ValueError, OSError, sqlite3.Error):
                if cached is None:
                    raise Fault("CATALOG_UNAVAILABLE", "Нет свежего каталога XField.", "Повторите просмотр каталога.") from None
        return cached[0], cached[1], stale

    def _support(self, model, entry, kind):
        from .live import catalog_schema_profile, schema_for_comparison

        mapping = self.maps.get(model)
        if self.automatic:
            if (AUTO_MODELS.get(model) != kind or model not in self.allowed or entry.get("kind", kind) != kind
                    or entry.get("provider", "xfield") != "xfield" or entry.get("available", True) is not True):
                return None, "UNSUPPORTED_MODEL"
            return (mapping, None) if mapping else (None, "UNSUPPORTED_SCHEMA")
        if (not mapping or model not in self.allowed or mapping.kind != kind
                or entry.get("provider", "xfield") != "xfield" or entry.get("available", True) is not True):
            return None, "UNSUPPORTED_MODEL"
        if model == CHARACTER_SWAP and self.connection is not None:
            return None, VIDEO_INPUT_SIMULATION_ONLY
        schema, _ = catalog_schema(entry)
        if schema is None:
            return None, "UNSUPPORTED_SCHEMA"
        active, _, reason = catalog_schema_profile(model, kind, schema)
        if reason or canonical(schema_for_comparison(mapping.schema)) != canonical(schema_for_comparison(active)):
            return None, "UNSUPPORTED_SCHEMA"
        return mapping, None

    def list_models(self, kind):
        stamp, entries, stale = self.catalog(kind)
        models = []
        for model, item in sorted(entries.items()):
            mapping, reason = self._support(model, item, kind)
            models.append(dict(model_id=model, kind=kind, available=not stale and reason is None,
                               operations=[mapping.operation] if mapping else [],
                               reason=reason or ("STALE_CATALOG" if stale else None)))
        return dict(models=models, catalog_at=stamp, stale=stale)

    def model(self, model, *, fresh=False):
        mapping, result, _ = self._catalog_model(model, fresh=fresh)
        return mapping, result

    def _catalog_model(self, model, *, fresh=False):
        if self.automatic:
            if fresh and (model not in AUTO_MODELS or model not in self.allowed):
                raise Fault("UNSUPPORTED_MODEL", "Модель не поддерживается или выключена в Manual.")
            kinds = (AUTO_MODELS[model],) if model in AUTO_MODELS else ("image", "video")
        elif fresh and model not in self.maps:
            raise Fault("UNSUPPORTED_MODEL", "Для ID нет разрешённой карты XField.")
        else:
            kinds = (self.maps[model].kind,) if model in self.maps else ("image", "video")
        for kind in kinds:
            stamp, entries, stale = self.catalog(kind, fresh=fresh)
            if model not in entries:
                continue
            entry = entries[model]
            mapping, reason = self._support(model, entry, kind)
            if fresh and not mapping:
                detail = ("Схема каталога несовместима с разрешёнными параметрами и референсами."
                          if reason == "UNSUPPORTED_SCHEMA" else "Модель недоступна в каталоге XField.")
                raise Fault(reason, detail if self.automatic else "Модель или схема не разрешена локальной картой.")
            return mapping, dict(model_id=model, kind=kind, available=not stale and reason is None,
                                 reason=reason or ("STALE_CATALOG" if stale else None), catalog_at=stamp, stale=stale), entry
        raise Fault("UNSUPPORTED_MODEL", "Модель отсутствует в каталоге XField.")

    def describe(self, model):
        mapping, result, entry = self._catalog_model(model)
        if model == CHARACTER_SWAP and self.connection:
            return dict(result, available=False, reason=VIDEO_INPUT_SIMULATION_ONLY)
        if mapping:
            result.update(input_schema=deepcopy(mapping.schema), schema_sha256=digest(canonical(mapping.schema)),
                          operations=[mapping.operation], unsupported_fields=[*sorted(catalog_exclusions(model)), "external_urls"],
                          references=dict(field=mapping.ref_field, minimum=mapping.ref_min, maximum=mapping.ref_max))
            rate = self._catalog_price(mapping, entry)
            if rate is not None and not result["stale"]:
                expiry = self._quote_expiry(rate, result["catalog_at"])
                if self.now() < expiry:
                    result["tariff"] = dict(rate.display(), source=self.quote_source, expires_at=expiry, rounding="ceiling_cent")
            if model == CHARACTER_SWAP:
                result["references"].update(video=dict(field="video_url", position=1, required=True,
                                                      extension=".mp4", mime="video/mp4", maximum_bytes=INPUT_LIMIT),
                                            image_start_position=2, simulation_only=True)
            elif mapping.operation == "image.edit" and mapping.ref_field == "image_urls":
                bounds = mapping.schema["properties"][mapping.ref_field]
                result["references"].update(minimum=max(mapping.ref_min, bounds.get("minItems", 0)),
                                            maximum=min(mapping.ref_max, bounds.get("maxItems", 9),
                                                        9 if model in EXTENDED_IMAGE_EDITS else 3))
        return result

    def prepare(self, model, operation, prompt, parameters, references, read_reference, ceiling=None, currency=DEFAULT_CURRENCY, *,
                read_video_reference=None, quote_details=False):
        swap = model == CHARACTER_SWAP
        if swap and self.connection:
            raise video_input_disabled()
        mapping, catalog, entry = self._catalog_model(model, fresh=True)
        video_names, image_names = (references[:1], references[1:]) if swap else ((), references)
        maximum = mapping.ref_max
        if operation == "image.edit":
            maximum = min(maximum, 9 if model in EXTENDED_IMAGE_EDITS else 3)
        if (operation != mapping.operation or not 1 <= len(prompt) <= 4000
                or not mapping.ref_min <= len(image_names) <= maximum
                or swap and (operation != "video.generate" or not video_names or read_video_reference is None
                             or (mapping.ref_field, mapping.ref_min, mapping.ref_max) != ("image_urls", 1, 3)
                             or not {"video_url", "image_urls"} <= set(mapping.schema.get("required", ())))):
            raise Fault("INVALID_INPUT", "Операция, длина текста или число файлов вне допустимых границ.")
        properties = mapping.schema["properties"]
        managed_fields = LOCAL_MEDIA_FIELDS | {"prompt"} | BLOCKED_INPUTS
        if parameters.keys() - (properties.keys() - managed_fields):
            raise Fault("INVALID_INPUT", "Есть неизвестные параметры или ссылки.")
        settings = {key: deepcopy(spec["default"]) for key, spec in properties.items()
                    if key not in managed_fields and "default" in spec}
        settings.update(parameters)
        settings = _normalize_settings(settings)
        # Manual, the reservation and fetch all cover exactly one result.
        if "num_images" in properties:
            if self.automatic and "num_images" not in parameters:
                settings["num_images"] = 1
            count = settings.setdefault("num_images", 1)
            if type(count) is not int or count != 1:
                raise Fault("INVALID_INPUT", "Одна заявка рассчитана на один результат. Укажите num_images = 1.")
        size = settings.get("image_size")
        if mapping.max_pixels and isinstance(size, dict):
            width, height = size.get("width"), size.get("height")
            if (type(width) is not int or type(height) is not int or width * height > mapping.max_pixels
                    or self.automatic and min(width, height) < 1):
                raise Fault("INVALID_INPUT", "Размер или площадь изображения вне допустимых границ.")
        duration = settings.get("duration")
        duration_bounds = duration_limits(model)
        lower, upper = duration_bounds
        if operation == "video.generate" and (swap or "duration" in settings) and (
                type(duration) is not int or not lower <= duration <= upper):
            raise Fault("INVALID_INPUT", f"Укажите длительность видео в целых секундах от {lower} до {upper}.")
        if self.connection or self.automatic or swap:
            def has_url(value):
                if isinstance(value, str):
                    return bool(re.search(r"(?i)\b(?:[a-z][a-z0-9+.-]*://|(?:https?|ftp|file|data|smb|javascript):)"
                                          r"|^\s*(?:[/\\]{2}|[a-z][a-z0-9+.-]*:)", value))
                if isinstance(value, dict):
                    return any(has_url(v) for v in value.values())
                return isinstance(value, list) and any(has_url(v) for v in value)

            if has_url(settings) or swap and has_url(prompt):
                raise Fault("INVALID_INPUT", "Параметры модели не могут содержать внешние ссылки.")
        # Reject bad settings and prices before opening files. Validate the exact body again below.
        placeholder = "data:image/png;base64,AA=="
        body = dict(settings, prompt=prompt)
        if swap:
            body["video_url"] = "data:video/mp4;base64,AA=="
        if mapping.ref_field and image_names:
            body[mapping.ref_field] = ([f"data:image/png;base64,{base64.b64encode(bytes([i])).decode('ascii')}"
                                        for i in range(len(image_names))] if mapping.ref_field == "image_urls" else placeholder)
        validator = Draft202012Validator(mapping.schema)
        if not validator.is_valid(body):
            raise Fault("INVALID_INPUT", "Параметры выходят за пределы схемы модели.")
        amount, quote, tariff_identity = self._price(mapping, settings, currency, entry,
                                                     catalog["catalog_at"], duration_bounds)
        check_ceiling(amount, ceiling)
        hashes = []
        total = 0

        def data_uri(name, reader, allowed_mimes):
            nonlocal total
            mime, raw = reader(name)
            if mime not in allowed_mimes:
                raise Fault("UNSAFE_FILE", "Тип файла не соответствует роли референса.")
            total += len(raw)
            if total > 9 * INPUT_LIMIT:
                raise Fault("INVALID_INPUT", "Общий размер референсов превышает предел.")
            hashes.append(digest(raw))
            return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")

        if swap:
            body["video_url"] = data_uri(video_names[0], read_video_reference, {"video/mp4"})
        image_mimes = {mime for mime, _ in IMAGE_FORMATS.values()}
        data = [data_uri(name, read_reference, image_mimes) for name in image_names]
        if mapping.ref_field and data:
            body[mapping.ref_field] = data if mapping.ref_field == "image_urls" else data[0]
        if not validator.is_valid(body):
            raise Fault("INVALID_INPUT", "Снимок не соответствует локальной схеме.")
        snap = Request("POST", ORIGIN, f"/queue/{model}", canonical(body))
        # _reserve rebuilds this fingerprint from a fresh GET before dispatch.
        identity = (mapping.request_hash(), tariff_identity) if self.automatic else tariff_identity
        return (snap, settings, tuple(hashes), amount, self.offers.fingerprint(model, mapping, identity),
                digest(canonical(mapping.schema)), mapping.kind, quote if quote_details else quote["expires_at"])

    @property
    def quote_source(self):
        return "catalog" if self.connection or self.automatic else "synthetic"

    @staticmethod
    def _quote_expiry(price, catalog_at):
        return min(catalog_at + CATALOG_TTL, price.expires_at or catalog_at + CATALOG_TTL)

    def _catalog_price(self, mapping, entry):
        price, _ = inspect_price(price_candidates(entry))
        properties = mapping.schema["properties"]
        if (price is None or price.expires_at is not None and self.now() >= price.expires_at
                or price.unit == "second" and (mapping.operation != "video.generate" or "duration" not in properties)
                or "" not in price.rates and "resolution" not in properties):
            return None
        return price

    def _price(self, mapping, settings, currency, entry, catalog_at, duration_bounds):
        price = self._catalog_price(mapping, entry)
        if price is None or price.currency != currency:
            raise Fault("PRICE_UNAVAILABLE", "Каталог не подтверждает действующую ставку в запрошенной валюте.")
        resolution = "" if "" in price.rates else settings.get("resolution")
        rate = price.rates.get(resolution) if isinstance(resolution, str) else None
        quantity = settings.get("duration") if price.unit == "second" else 1
        if rate is None or price.unit == "second" and (type(quantity) is not int or not duration_bounds[0] <= quantity <= duration_bounds[1]):
            raise Fault("PRICE_UNAVAILABLE", "Нет ставки для выбранного разрешения или длительности.")
        expiry = self._quote_expiry(price, catalog_at)
        if not catalog_at <= self.now() < expiry:
            raise Fault("PRICE_UNAVAILABLE", "Ставка каталога просрочена.", "Повторите подготовку по свежему каталогу.")
        with localcontext() as ctx:
            ctx.prec = 40  # 12 integer + 24 fractional digits, then a duration up to 30 seconds.
            amount = (Decimal(rate) * quantity).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        if amount * 100 > MAX_UNITS:
            raise Fault("PRICE_LIMIT", "Расчётная сумма выше поддерживаемого предела.")
        quote = dict(type="estimate", source=self.quote_source, expires_at=expiry, unit=price.unit,
                     rounding="ceiling_cent", quantity=quantity, rate=rate)
        return str(amount), quote, price.identity()

    def submit(self, snapshot, attempt, post_guard):
        if self.connection:
            self.connection.check_ready()
        return self.transport.request(snapshot, timeout=30, attempt=attempt, post_guard=post_guard)

    def job(self, model, request_id, op, *, before_send=None, on_retry_after=None):
        if not segment(model) or not segment(request_id):
            raise Fault("INVALID_ID")
        method, suffix = {"status": ("GET", "/status"), "fetch": ("GET", ""), "cancel": ("PUT", "/cancel")}[op]
        return self._request(method, f"/queue/{model}/requests/{request_id}{suffix}", before_send=before_send,
                             on_retry_after=on_retry_after)

    def download(self, url, timeout, *, before_send=None, on_retry_after=None, delivery_profile=None):
        connection = self.connection
        hosts = connection.contract().hosts if connection else self.delivery_hosts
        if delivery_profile is not None and delivery_profile.hosts != hosts:
            raise Fault("UNSAFE_DELIVERY", "Правила выдачи изменились. Повторите fetch по тому же job_id.")
        host = delivery_target(url, external_only=hosts is None).hostname
        if hosts is not None and host not in hosts:
            raise Fault("UNSAFE_DELIVERY", "Адрес выдачи не разрешён.")

        def recheck_delivery():
            if before_send is not None and not before_send():
                return False
            if hosts != connection.contract().hosts:
                raise Fault("UNSAFE_DELIVERY", "Правила выдачи изменились. Повторите fetch по тому же job_id.")
            return True

        # Downloads have an independent transport method: no authentication or redirects.
        return self.transport.download(url, timeout=timeout, before_send=recheck_delivery if connection else before_send,
                                       on_retry_after=on_retry_after, **({"external_only": True} if hosts is None else {}))
