import base64
import re
import sqlite3
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING, localcontext
from threading import RLock
from typing import Callable, Iterable
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from .catalog import catalog_schema, inspect_price, price_candidates
from .common import Fault, bounded_json, canonical, digest, segment
from .files import IMAGE_FORMATS, INPUT_LIMIT
from .policy import ACCOUNT_MAX

ORIGIN = "https://xfield.cloud.brutal.ai/api/v1"
API_REVISION = "r2"
CATALOG_TTL = 300
CHARACTER_SWAP = "minimax-h3-character-swap"
EXTENDED_IMAGE_EDITS = frozenset({"seedream-5.5-edit", "wan-2.7-edit"})
LOCAL_MEDIA_FIELDS = frozenset({"image_url", "image_urls", "video_url"})
VIDEO_INPUT_SIMULATION_ONLY = "VIDEO_INPUT_SIMULATION_ONLY"
_CATALOG_EXCLUSIONS = frozenset({"webhook_url"})
_CHARACTER_MODELS = frozenset({"krea2-gonzalomo-v4-snapshot", "pinkcherry-1.8"})
BLOCKED_INPUTS = _CATALOG_EXCLUSIONS | {"character", "characters", "loras"}


def catalog_exclusions(model):
    return BLOCKED_INPUTS if model in _CHARACTER_MODELS else _CATALOG_EXCLUSIONS


def duration_limits(model):
    return (4, 30) if model == CHARACTER_SWAP else (2, 15)


def video_input_disabled():
    return Fault(VIDEO_INPUT_SIMULATION_ONLY, "Локальный MP4 для H3 доступен только в имитации. "
                 "Формат передачи видео в XField не подтверждён.")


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


def _normalize_settings(value):
    # JSON Schema treats 20 and 20.0 as the same integer. The operation key must too.
    if isinstance(value, dict):
        return {key: _normalize_settings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_settings(item) for item in value]
    return int(value) if type(value) is float and value.is_integer() else value


class Offers:
    """Session-local revisions shared by Manual and MCP, never a cache for authorizing a request."""
    def __init__(self):
        self.lock = RLock()
        self.versions = {}

    def observe(self, model, identity):
        with self.lock:
            previous, revision = self.versions.get(model, (None, 0))
            if identity != previous:
                self.versions[model] = identity, revision + 1

    def fingerprint(self, model, mapping, expected=None):
        with self.lock:
            identity, revision = self.versions.get(model, (None, 0))
            if identity is None or expected is not None and expected != identity:
                raise Fault("PRICE_UNAVAILABLE", "Тариф изменился. Подготовьте новый план.")
            return digest(canonical([asdict(mapping), identity, revision]))


class Adapter:
    def __init__(self, transport, maps, allowed, delivery_hosts, now, *, account_slots=ACCOUNT_MAX, connection=None,
                 offers=None):
        self.transport, self.maps, self.allowed = transport, maps, frozenset(allowed)
        self.delivery_hosts, self.now = frozenset(delivery_hosts), now
        self.account_slots = account_slots
        self.connection = connection
        self.connection_revision = ""
        self.cache = {}
        self.offers = offers or Offers()

    def refresh_connection(self, *, paid=False):
        if self.connection:
            profile, revision = self.connection.check_ready(paid=paid)
            if revision != self.connection_revision:
                self.maps, self.allowed, self.delivery_hosts = profile.maps, profile.allowed, profile.hosts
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
            if not isinstance(row, dict) or row.get("kind", kind) != kind or not segment(row.get("id")):
                raise InvalidCatalogReply
            if row["id"] in items:
                raise InvalidCatalogReply
            items[row["id"]] = deepcopy(row)
        for model, mapping in self.maps.items():
            if mapping.kind != kind:
                continue
            entry = items.get(model, {})
            price = inspect_price(price_candidates(entry))[0] if self._support(model, entry, kind)[0] else None
            self.offers.observe(model, price.identity() if price else None)
        return items

    def catalog(self, kind, *, fresh=False):
        # Fresh callers must verify with the provider, never with a prior snapshot.
        cached = None if fresh else self.cache.get(kind)
        now = self.now()
        stale = cached is None or not 0 <= now - cached[0] < CATALOG_TTL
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
        if fresh and model not in self.maps:
            raise Fault("UNSUPPORTED_MODEL", "Для ID нет разрешённой карты XField.")
        kinds = (self.maps[model].kind,) if model in self.maps else ("image", "video")
        for kind in kinds:
            stamp, entries, stale = self.catalog(kind, fresh=fresh)
            if model not in entries:
                continue
            entry = entries[model]
            mapping, reason = self._support(model, entry, kind)
            if fresh and not mapping:
                raise Fault(reason, "Модель или схема не разрешена локальной картой.")
            return mapping, dict(model_id=model, kind=kind, available=not stale and reason is None,
                                 reason=reason or ("STALE_CATALOG" if stale else None), catalog_at=stamp, stale=stale), entry
        raise Fault("UNSUPPORTED_MODEL", "Модель отсутствует в каталоге XField.")

    def describe(self, model):
        mapping, result = self.model(model)
        if model == CHARACTER_SWAP and self.connection:
            return dict(result, available=False, reason=VIDEO_INPUT_SIMULATION_ONLY)
        if mapping:
            result.update(input_schema=deepcopy(mapping.schema), schema_sha256=digest(canonical(mapping.schema)),
                          operations=[mapping.operation], unsupported_fields=[*sorted(catalog_exclusions(model)), "external_urls"],
                          references=dict(field=mapping.ref_field, minimum=mapping.ref_min, maximum=mapping.ref_max),
                          tariff=dict(source=mapping.tariff_source, version=mapping.tariff_version,
                                      expires_at=mapping.tariff_expiry, currency=mapping.currency,
                                      rates=dict(mapping.rates), unit="second" if mapping.per_second else "request",
                                      rounding="ceiling_cent"))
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

    def prepare(self, model, operation, prompt, parameters, references, read_reference, ceiling, currency, *,
                read_video_reference=None):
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
            count = settings.setdefault("num_images", 1)
            if type(count) is not int or count != 1:
                raise Fault("INVALID_INPUT", "Одна заявка рассчитана на один результат. Укажите num_images = 1.")
        size = settings.get("image_size")
        if mapping.max_pixels and isinstance(size, dict):
            width, height = size.get("width"), size.get("height")
            if type(width) is not int or type(height) is not int or width * height > mapping.max_pixels:
                raise Fault("INVALID_INPUT", "Площадь изображения выше предела модели.")
        duration = settings.get("duration")
        duration_bounds = duration_limits(model)
        lower, upper = duration_bounds
        if operation == "video.generate" and (swap or "duration" in settings) and (
                type(duration) is not int or not lower <= duration <= upper):
            raise Fault("INVALID_INPUT", f"Укажите длительность видео в целых секундах от {lower} до {upper}.")
        if self.connection or swap:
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
        amount, tariff_expiry, tariff_identity = self._price(mapping, settings, ceiling, currency, entry,
                                                            catalog["catalog_at"], duration_bounds)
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
        return (snap, settings, tuple(hashes), amount, self.offers.fingerprint(model, mapping, tariff_identity),
                digest(canonical(mapping.schema)), mapping.kind, tariff_expiry)

    def _price(self, mapping, settings, ceiling, currency, entry, catalog_at, duration_bounds):
        rate_key = settings.get("resolution", "") if mapping.per_second else ""
        raw = dict(mapping.rates).get(rate_key)
        duration = settings.get("duration")
        now = self.now()
        if (currency != mapping.currency or now >= mapping.tariff_expiry or raw is None
                or not mapping.tariff_version or not mapping.tariff_source
                or mapping.per_second and (type(duration) is not int or not duration_bounds[0] <= duration <= duration_bounds[1])):
            raise Fault("PRICE_UNAVAILABLE", "Нет действующего тарифа в запрошенной валюте.")
        if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", ceiling):
            raise Fault("INVALID_INPUT", "Потолок должен быть десятичной строкой.")
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", raw):
            raise Fault("PRICE_UNAVAILABLE", "Нет действующего тарифа в запрошенной валюте.")
        price, _ = inspect_price(price_candidates(entry))
        unit = "second" if mapping.per_second else "request"
        if (price is None or price.currency != currency or price.unit != unit or rate_key not in price.rates
                or Decimal(price.rates[rate_key]) != Decimal(raw)):
            raise Fault("PRICE_UNAVAILABLE", "Каталог не подтверждает точную ставку локальной карты.",
                        "Сверьте тариф в Manual и проверьте локальную карту; подготовьте новый план.")
        expiry = min(mapping.tariff_expiry, catalog_at + CATALOG_TTL, price.expires_at or mapping.tariff_expiry)
        if not catalog_at <= now < expiry:
            raise Fault("PRICE_UNAVAILABLE", "Ставка каталога просрочена.", "Повторите подготовку по свежему каталогу.")
        with localcontext() as ctx:
            ctx.prec = 32
            amount = (Decimal(raw) * (settings["duration"] if mapping.per_second else 1)).quantize(
                Decimal("0.01"), rounding=ROUND_CEILING)
        if amount > Decimal(ceiling):
            raise Fault("PRICE_LIMIT", "Расчётная сумма превышает потолок.")
        return str(amount), expiry, price.identity()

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

    def download(self, url, timeout, *, before_send=None, on_retry_after=None):
        connection = self.connection
        hosts = connection.contract().hosts if connection else self.delivery_hosts
        try:
            if not isinstance(url, str) or len(url) > 4096 or not re.fullmatch(r"[!-~]+", url) or "\\" in url:
                raise ValueError
            target = urlsplit(url)
            host = target.hostname
            if (target.scheme != "https" or host not in hosts or target.port not in (None, 443)
                    or target.username is not None or target.password is not None or target.fragment
                    or not target.path.startswith("/")):
                raise ValueError
        except ValueError:
            raise Fault("UNSAFE_DELIVERY", "Адрес выдачи не разрешён.") from None

        def recheck_delivery():
            if before_send is not None and not before_send():
                return False
            if host not in connection.contract().hosts:
                raise Fault("UNSAFE_DELIVERY", "Адрес выдачи не разрешён.")
            return True

        # Downloads have an independent transport method: no authentication or redirects.
        return self.transport.download(url, timeout=timeout, before_send=recheck_delivery if connection else before_send,
                                       on_retry_after=on_retry_after)
