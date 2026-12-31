import base64
import ipaddress
import re
import sqlite3
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING, localcontext
from typing import Callable, Iterable
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from .common import Fault, bounded_json, canonical, digest, segment
from .policy import ACCOUNT_MAX

ORIGIN = "https://xfield.cloud.brutal.ai/api/v1"
API_REVISION = "r2"
CATALOG_TTL = 300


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


class Adapter:
    def __init__(self, transport, maps, allowed, delivery_hosts, now, *, account_slots=ACCOUNT_MAX, connection=None):
        self.transport, self.maps, self.allowed = transport, maps, frozenset(allowed)
        self.delivery_hosts, self.now = frozenset(delivery_hosts), now
        self.account_slots = account_slots
        self.connection = connection
        self.connection_revision = ""
        self.cache = {}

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
            raise ValueError
        if reply.status in (401, 403):
            raise Fault("CHECK_ACCESS", "XField отклонил запрос каталога.", "Проверьте ключ и доступ аккаунта.")
        if reply.status != 200 or not isinstance(reply.data, dict):
            raise ValueError
        records = reply.data.get("data")
        bounded_json(records, chars=96_000, nodes=8192)
        if not isinstance(records, list) or len(records) > 256:
            raise ValueError
        items = {}
        for row in records:
            if not isinstance(row, dict) or row.get("kind", kind) != kind or not segment(row.get("id")):
                raise ValueError
            if row["id"] in items:
                raise ValueError
            items[row["id"]] = deepcopy(row)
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
        mapping = self.maps.get(model)
        if (not mapping or model not in self.allowed or mapping.kind != kind
                or entry.get("provider", "xfield") != "xfield" or entry.get("available", True) is not True):
            return None, "UNSUPPORTED_MODEL"
        schema = entry.get("input_schema")
        if not isinstance(schema, dict) or canonical(mapping.schema) != canonical(schema):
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
        if fresh and model not in self.maps:
            raise Fault("UNSUPPORTED_MODEL", "Для ID нет разрешённой карты XField.")
        kinds = (self.maps[model].kind,) if model in self.maps else ("image", "video")
        for kind in kinds:
            stamp, entries, stale = self.catalog(kind, fresh=fresh)
            if model not in entries:
                continue
            mapping, reason = self._support(model, entries[model], kind)
            if fresh and not mapping:
                raise Fault(reason, "Модель или схема не разрешена локальной картой.")
            return mapping, dict(model_id=model, kind=kind, available=not stale and reason is None,
                                 reason=reason or ("STALE_CATALOG" if stale else None), catalog_at=stamp, stale=stale)
        raise Fault("UNSUPPORTED_MODEL", "Модель отсутствует в каталоге XField.")

    def describe(self, model):
        mapping, result = self.model(model)
        if mapping:
            result.update(input_schema=deepcopy(mapping.schema), schema_sha256=digest(canonical(mapping.schema)),
                          operations=[mapping.operation], unsupported_fields=["webhook_url", "external_urls"],
                          references=dict(field=mapping.ref_field, minimum=mapping.ref_min, maximum=mapping.ref_max),
                          tariff=dict(source=mapping.tariff_source, version=mapping.tariff_version,
                                      expires_at=mapping.tariff_expiry, currency=mapping.currency,
                                      rates=dict(mapping.rates), unit="second" if mapping.per_second else "request",
                                      rounding="ceiling_cent"))
        return result

    def prepare(self, model, operation, prompt, parameters, references, read_reference, ceiling, currency):
        mapping, _ = self.model(model, fresh=True)
        if (operation != mapping.operation or not 1 <= len(prompt) <= 4000
                or not mapping.ref_min <= len(references) <= mapping.ref_max):
            raise Fault("INVALID_INPUT", "Операция, длина текста или число файлов вне допустимых границ.")
        properties = mapping.schema["properties"]
        if parameters.keys() - (properties.keys() - {"prompt", mapping.ref_field}):
            raise Fault("INVALID_INPUT", "Есть неизвестные параметры или ссылки.")
        settings = {key: deepcopy(spec["default"]) for key, spec in properties.items()
                    if key not in ("prompt", mapping.ref_field) and "default" in spec}
        settings.update(parameters)
        settings = _normalize_settings(settings)
        size = settings.get("image_size")
        if mapping.max_pixels and isinstance(size, dict):
            width, height = size.get("width"), size.get("height")
            if type(width) is not int or type(height) is not int or width * height > mapping.max_pixels:
                raise Fault("INVALID_INPUT", "Площадь изображения выше предела модели.")
        if type(settings.get("duration")) is int and not 2 <= settings["duration"] <= 15:
            raise Fault("INVALID_INPUT", "Длительность видео вне допустимого диапазона.")
        if self.connection:
            def has_url(value):
                if isinstance(value, str):
                    return bool(re.search(r"(?i)\b(?:[a-z][a-z0-9+.-]*://|(?:https?|ftp|file|data|smb|javascript):)"
                                          r"|^\s*(?:[/\\]{2}|[a-z][a-z0-9+.-]*:)", value))
                if isinstance(value, dict):
                    return any(has_url(v) for v in value.values())
                return isinstance(value, list) and any(has_url(v) for v in value)

            if has_url(settings):
                raise Fault("INVALID_INPUT", "Параметры модели не могут содержать внешние ссылки.")
        # Reject bad settings and prices before opening files. Validate the exact body again below.
        placeholder = "data:image/png;base64,AA=="
        body = dict(settings, prompt=prompt)
        if mapping.ref_field:
            if references:
                body[mapping.ref_field] = [placeholder] * len(references) if mapping.ref_field == "image_urls" else placeholder
        validator = Draft202012Validator(mapping.schema)
        if not validator.is_valid(body):
            raise Fault("INVALID_INPUT", "Параметры выходят за пределы схемы модели.")
        amount = self._price(mapping, settings, ceiling, currency)
        hashes, data = [], []
        total = 0
        for name in references:
            mime, raw = read_reference(name)
            total += len(raw)
            if total > 9 * 20_000_000:
                raise Fault("INVALID_INPUT", "Общий размер референсов превышает предел.")
            hashes.append(digest(raw))
            data.append(f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"))
        if mapping.ref_field and data:
            body[mapping.ref_field] = data if mapping.ref_field == "image_urls" else data[0]
        if not validator.is_valid(body):
            raise Fault("INVALID_INPUT", "Снимок не соответствует локальной схеме.")
        snap = Request("POST", ORIGIN, f"/queue/{model}", canonical(body))
        return (snap, settings, tuple(hashes), amount, digest(canonical(asdict(mapping))),
                digest(canonical(mapping.schema)), mapping.kind, mapping.tariff_expiry)

    def _price(self, mapping, settings, ceiling, currency):
        raw = dict(mapping.rates).get(settings.get("resolution", "") if mapping.per_second else "")
        if (currency != mapping.currency or self.now() >= mapping.tariff_expiry or raw is None
                or not mapping.tariff_version or not mapping.tariff_source
                or mapping.per_second and (type(settings.get("duration")) is not int or not 2 <= settings["duration"] <= 15)):
            raise Fault("PRICE_UNAVAILABLE", "Нет действующего тарифа в запрошенной валюте.")
        if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", ceiling):
            raise Fault("INVALID_INPUT", "Потолок должен быть десятичной строкой.")
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", raw):
            raise Fault("PRICE_UNAVAILABLE", "Нет действующего тарифа в запрошенной валюте.")
        with localcontext() as ctx:
            ctx.prec = 32
            amount = (Decimal(raw) * (settings["duration"] if mapping.per_second else 1)).quantize(
                Decimal("0.01"), rounding=ROUND_CEILING)
        if amount > Decimal(ceiling):
            raise Fault("PRICE_LIMIT", "Расчётная сумма превышает потолок.")
        return str(amount)

    def submit(self, snapshot, attempt, before_send):
        if self.connection:
            self.connection.check_ready()
        return self.transport.request(snapshot, timeout=30, attempt=attempt, before_send=before_send)

    def job(self, model, request_id, op, *, before_send=None, on_retry_after=None):
        if not segment(model) or not segment(request_id):
            raise Fault("INVALID_ID")
        method, suffix = {"status": ("GET", "/status"), "fetch": ("GET", ""), "cancel": ("PUT", "/cancel")}[op]
        return self._request(method, f"/queue/{model}/requests/{request_id}{suffix}", before_send=before_send,
                             on_retry_after=on_retry_after)

    def download(self, url, timeout, *, before_send=None, on_retry_after=None):
        hosts = self.connection.contract().hosts if self.connection else self.delivery_hosts
        try:
            if not isinstance(url, str) or len(url) > 4096 or not re.fullmatch(r"[!-~]+", url) or "\\" in url:
                raise ValueError
            target = urlsplit(url)
            if (target.scheme != "https" or target.hostname not in hosts or target.port not in (None, 443)
                    or target.username is not None or target.password is not None or target.fragment
                    or not target.path.startswith("/")):
                raise ValueError
        except ValueError:
            raise Fault("UNSAFE_DELIVERY", "Адрес выдачи не разрешён.") from None

        def allow_peer(peer):
            try:
                address = ipaddress.ip_address(peer)
                address = getattr(address, "ipv4_mapped", None) or address
                # is_global alone accepts multicast, and IPv6 transition ranges can embed IPv4.
                if not address.is_global or address.is_multicast or address.is_reserved or getattr(address, "is_site_local", False):
                    raise ValueError
                if address.version == 6 and any(address in ipaddress.ip_network(net) for net in ("2002::/16", "2001::/32", "64:ff9b::/96", "64:ff9b:1::/48")):
                    raise ValueError
            except ValueError:
                raise Fault("UNSAFE_DELIVERY", "IP фактического соединения не разрешён.") from None

        # The transport must validate the actual connected peer before sending a request.
        # Downloads have an independent transport method: no authentication or redirects.
        return self.transport.download(url, check_peer=allow_peer, timeout=timeout, before_send=before_send,
                                       on_retry_after=on_retry_after)
