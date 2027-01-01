"""Allowlisted projections of untrusted catalog records; never an importable map."""
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .common import canonical

_PRICE_KEYS = ("price", "pricing", "tariff")
_RATE_FIELDS = frozenset({"amount", "rates", "by_resolution"})
_PRICE_FIELD_SET = _RATE_FIELDS | {"currency", "unit", "expires_at"}
_MEDIA_METERS = frozenset({"prompt", "completion", "image", "image_output", "video_output"})
_DISPLAY_RATES = _RATE_FIELDS | _MEDIA_METERS | {
    "request", "video_second",
    "starting_at", "price", "rate", "unit_price", "fixed_price", "base_price", "min_price", "max_price",
    "price_per_second", "per_second", "per_request", "price_per_request", "per_resolution",
    "price_by_resolution", "rates_by_resolution", "per_second_by_resolution", "price_per_second_by_resolution",
}
# Manual may inspect unfamiliar combinations of pricing terms. Never echo arbitrary
# object keys, account data or URLs, and never use this vocabulary to approve a price.
_PRICE_WORDS = frozenset("""
    amount amounts at base billing by cache cached completion cost costs credit credits currency
    default discount fee fees fixed flat from generation image images input kind max maximum media
    min minimum mode model output per price prices pricing prompt rate rates read request requests
    resolution resolutions run second seconds sec size sizes starting tier tiers token tokens total
    type unit units usd video write text audio batch million mtok cents tiered variants value
    internal reasoning web search inputcache inputcached inputuncached uncached megapixel pixel
""".split())
_RATE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,24})?")
_RESOLUTION = re.compile(r"(?:[1-9][0-9]{1,4}p(?:[-_](?:portrait|landscape|square))?|"
                         r"[1-9][0-9]{1,4}x[1-9][0-9]{1,4}|[1248][kK])")


class CatalogNumber(float):
    """Retain the catalog's decimal lexeme alongside its ordinary JSON behavior."""
    def __new__(cls, token):
        result = super().__new__(cls, token)
        if not math.isfinite(result):
            raise ValueError("non-finite JSON")
        result.token = token
        return result

    def __getnewargs__(self):
        return (self.token,)


def _faithful_schema(node):
    if isinstance(node, dict):
        return all(_faithful_schema(child) for child in node.values())
    if isinstance(node, list):
        return all(_faithful_schema(child) for child in node)
    if isinstance(node, CatalogNumber):
        # Do not let different wire constraints collapse to the same binary float.
        try:
            return len(node.token) <= 128 and Decimal(node.token) == Decimal(str(float(node)))
        except InvalidOperation:
            return False
    return True


def catalog_schema(row):
    nested = row.get("xfield", {})
    if not isinstance(nested, dict):
        return None, "invalid"
    flat_present, nested_present = "input_schema" in row, "input_schema" in nested
    if flat_present and nested_present:
        flat, schema = row["input_schema"], nested["input_schema"]
        if (not isinstance(flat, dict) or not isinstance(schema, dict) or not _faithful_schema(flat)
                or not _faithful_schema(schema) or canonical(flat) != canonical(schema)):
            return None, "conflict"
        return schema, "both"
    if not flat_present and not nested_present:
        return None, "missing"
    schema = (nested if nested_present else row)["input_schema"]
    return (schema if isinstance(schema, dict) and _faithful_schema(schema) else None,
            "xfield.input_schema" if nested_present else "input_schema")


def price_candidates(row):
    nested = row.get("xfield")
    return [(prefix + key, owner[key]) for prefix, owner in (("", row), ("xfield.", nested))
            if isinstance(owner, dict) for key in _PRICE_KEYS if key in owner]


def _rate(value):
    if isinstance(value, str):
        return value if _RATE.fullmatch(value) else None
    if type(value) is int:
        return str(value) if 0 <= value < 10**12 else None
    if not isinstance(value, CatalogNumber) or len(value.token) > 64:
        return None  # A bare binary float cannot establish an exact price.
    try:
        number = Decimal(value.token)
    except InvalidOperation:
        return None
    if number.is_signed() or not -24 <= number.as_tuple().exponent <= 11 or number.adjusted() >= 12:
        return None
    return format(number, "f")


@dataclass(frozen=True)
class CatalogPrice:
    currency: str
    unit: str
    rates: dict
    expires_at: int | None

    def identity(self):
        # Exact numeric equality, without rounding or binding to wire spelling.
        rates = {}
        for key, value in self.rates.items():
            whole, _, fraction = value.partition(".")
            rates[key] = (whole.lstrip("0") or "0", fraction.rstrip("0"))
        return self.currency, self.unit, rates, self.expires_at

    def display(self):
        return dict(currency=self.currency, unit=self.unit, rates=self.rates)


def _parse_price(source, value):
    if not isinstance(value, dict):
        return None
    if source == "pricing" and "request" in value:
        # XField media prices are in USD. For timed video, request is an
        # example total, not a fee or a fallback for a missing resolution.
        if (value.keys() - _MEDIA_METERS - {"request", "video_second", "expires_at"}
                or _rate(value["request"]) is None
                or any((rate := _rate(value.get(key))) is None or Decimal(rate) != 0 for key in _MEDIA_METERS)):
            return None
        if "video_second" in value:
            normalized = dict(currency="USD", unit="second", by_resolution=value["video_second"])
        else:
            normalized = dict(currency="USD", unit="request", amount=value["request"])
        if "expires_at" in value:
            normalized["expires_at"] = value["expires_at"]
        value = normalized
    if value.keys() - _PRICE_FIELD_SET:
        return None
    currency, unit = value.get("currency"), value.get("unit")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency) or unit not in ("request", "second"):
        return None
    expires_at = value.get("expires_at")
    if "expires_at" in value and (type(expires_at) is not int or expires_at <= 0):
        return None
    fields = value.keys() & _RATE_FIELDS
    if len(fields) != 1:
        return None
    field = next(iter(fields))
    entries = {"": value[field]} if field == "amount" else value[field]
    if not isinstance(entries, dict) or not 1 <= len(entries) <= 64:
        return None
    if not (field != "by_resolution" and entries.keys() == {""}
            or all(isinstance(key, str) and _RESOLUTION.fullmatch(key) for key in entries)):
        return None
    rates = {key: _rate(entry) for key, entry in entries.items()}
    if None in rates.values():
        return None
    return CatalogPrice(currency, unit, rates, expires_at)


def inspect_price(candidates):
    prices = [_parse_price(source, value) for source, value in candidates]
    if not prices or None in prices:
        return None, "unrecognized"
    first = prices[0]
    if any(price.identity() != first.identity() for price in prices[1:]):
        return None, "conflict"
    return first, None


def _type(value):
    if isinstance(value, CatalogNumber):
        return "number"
    return {dict: "object", list: "array", str: "string", int: "number", float: "number",
            bool: "boolean", type(None): "null"}.get(type(value), "unknown")


def price_shape(candidates):
    result = []
    for source, value in candidates:
        item = dict(source=source, type=_type(value))
        if isinstance(value, dict):
            fields, numbers = {}, {}
            for key, child in value.items():
                if len(fields) >= 32:
                    break
                if key not in _PRICE_FIELD_SET and not (len(key) <= 48 and set(key.split("_")) <= _PRICE_WORDS):
                    continue
                fields[key] = _type(child)
                if key not in _DISPLAY_RATES or len(numbers) >= 64:
                    continue
                if isinstance(child, dict):
                    if key in _MEDIA_METERS or key == "request":
                        continue  # These meters are scalars, never resolution tables.
                    for size, amount in child.items():
                        if len(numbers) >= 64:
                            break
                        if _RESOLUTION.fullmatch(size) and (rate := _rate(amount)) is not None:
                            numbers[f"{key}.{size}"] = rate
                elif (rate := _rate(child)) is not None:
                    numbers[key] = rate
            item.update(fields=fields, other_fields=len(value) - len(fields))
            if numbers:
                item["numbers"] = numbers
        result.append(item)
    return result
