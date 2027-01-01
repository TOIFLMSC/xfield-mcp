"""Read-only Manual catalog inspection. The result is not an importable profile."""
import re
import time

from jsonschema import Draft202012Validator

from . import transport
from .adapter import CHARACTER_SWAP, CatalogServerError, InvalidCatalogReply, duration_limits
from .catalog import CatalogNumber, catalog_schema, inspect_price, price_candidates, price_shape
from .common import Fault
from .live import SCHEMA_ANNOTATIONS, catalog_schema_profile

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")
_SCALAR_TYPES = {str: "string", int: "integer", float: "number", CatalogNumber: "number", bool: "boolean", type(None): "null"}
_BOUNDS = ("minimum", "maximum", "multipleOf", "exclusiveMinimum", "exclusiveMaximum",
           "minItems", "maxItems", "minLength", "maxLength")
_SIZE_FIELDS = frozenset({"image_size", "size"})
_RESOLUTIONS = frozenset(
    f"{line}{suffix}" for line in ("360p", "480p", "540p", "576p", "720p", "768p", "960p", "1080p", "1440p", "2160p")
    for suffix in ("", "_portrait", "_landscape", "_square", "-portrait", "-landscape", "-square")
) | frozenset("1k 2k 4k 8k 1K 2K 4K 8K 512x512 768x768 1024x1024 720x1280 1280x720 1080x1920 1920x1080 "
              "draft standard native portrait square sample".split())
_SIZES = frozenset(size + suffix for size in "square portrait landscape portrait_4_3 landscape_4_3 tall wide ultrawide".split()
                   for suffix in ("", "_2k")) | {"square_hd", "portrait_16_9", "landscape_16_9"}
_FORMATS = frozenset({"jpg", "jpeg", "png", "webp", "mp4"})
_STRING_OPTIONS = dict(resolution=_RESOLUTIONS, image_size=_SIZES, size=_SIZES,
                       orientation=frozenset({"portrait", "landscape", "square"}),
                       aspect_ratio=frozenset("1:1 2:3 3:2 3:4 4:3 4:5 5:4 9:16 16:9 9:21 21:9".split()),
                       format=_FORMATS, output_format=_FORMATS,
                       quality=frozenset("low medium high standard hd".split()))
_INTEGER_OPTIONS = dict(width=(1, 8192), height=(1, 8192), duration=(1, 30), fps=(1, 120),
                        steps=(1, 150), num_inference_steps=(1, 150), num_images=(1, 9))
_BOOLEAN_OPTIONS = frozenset({"audio", "generate_audio", "enable_safety_checker"})


def _public_choices(node, option):
    choices = node.get("enum")
    if not isinstance(choices, list):
        # A size selector can be either a preset or a custom object. Only lift
        # a simple string-enum branch disjoint from a single object branch.
        union = "anyOf" if "anyOf" in node else "oneOf"
        branches = node.get(union)
        if (option not in _SIZE_FIELDS or node.keys() - SCHEMA_ANNOTATIONS - {union, "default"}
                or not isinstance(branches, list) or len(branches) != 2 or not all(isinstance(b, dict) for b in branches)):
            return []
        for preset, custom in (branches, branches[::-1]):
            if (custom.get("type") == "object" and preset.get("type", "string") == "string"
                    and not preset.keys() - SCHEMA_ANNOTATIONS - {"enum", "type"}):
                return _public_choices(preset, option)
        return []
    if option in _STRING_OPTIONS:
        return [value for value in choices if type(value) is str and value in _STRING_OPTIONS[option]]
    if option in _INTEGER_OPTIONS:
        lo, hi = _INTEGER_OPTIONS[option]
        return [value for value in choices if type(value) is int and lo <= value <= hi]
    if option in _BOOLEAN_OPTIONS:
        return [value for value in choices if type(value) is bool]
    return []


def _shape(node, *, root=False, option=None):
    """Project only schema structure from a catalog already bounded on ingestion."""
    if not isinstance(node, dict):
        return None
    shape = {key: float(node[key]) if isinstance(node[key], CatalogNumber) else node[key]
             for key in _BOUNDS if type(node.get(key)) in (int, float, CatalogNumber)}
    for key in ("additionalProperties", "uniqueItems"):
        if type(node.get(key)) is bool:
            shape[key] = node[key]
    declared = node.get("type")
    if declared in _TYPES:
        shape["type"] = declared
    elif isinstance(declared, list) and all(value in _TYPES for value in declared):
        shape["type"] = list(declared)
    choices = node.get("enum")
    if isinstance(choices, list):
        shape["enum_count"] = len(choices)
        shape["enum_types"] = sorted({_SCALAR_TYPES[type(value)] for value in choices if type(value) in _SCALAR_TYPES})
    public = _public_choices(node, option)
    if public:
        shape["enum"] = public
    default = node.get("default")
    if option in _STRING_OPTIONS and default in public:
        shape["default"] = default
    if option == "duration":
        # catalog_schema already checked that parsing preserved the exact value.
        for key in ("minimum", "maximum", "default"):
            value = node.get(key)
            if type(value) in (int, float, CatalogNumber) and 1 <= value <= 30 and int(value) == value:
                shape[key] = int(value)
    props = node.get("properties")
    if isinstance(props, dict):
        shape["properties"] = {key: _shape(child, option=key if root or option in _SIZE_FIELDS and key in {"width", "height"}
                                           else None) or {} for key, child in props.items()
                               if isinstance(key, str) and _NAME.fullmatch(key)}
    required = node.get("required")
    if isinstance(required, list):
        shape["required"] = [key for key in required if isinstance(key, str) and _NAME.fullmatch(key)]
    if isinstance(node.get("items"), dict):
        shape["items"] = _shape(node["items"]) or {}
    elif type(node.get("items")) is bool:
        shape["items"] = node["items"]
    for key in ("oneOf", "anyOf", "allOf", "prefixItems"):
        if isinstance(node.get(key), list):
            shape[key] = [_shape(child, option=option) or {} for child in node[key] if isinstance(child, dict)]
    return shape or None


def _state(adapter, model, entry, kind, schema, source):
    provider, available = entry.get("provider", "xfield"), entry.get("available", True)
    if schema is None:
        return "invalid", {"conflict": "schema_conflict", "missing": "schema_missing"}.get(source, "schema_unsupported"), []
    if not isinstance(provider, str) or type(available) is not bool:
        return "invalid", "schema_unsupported", []
    _, excluded, reason = catalog_schema_profile(model, kind, schema, for_display=True)
    if reason:
        return "invalid", reason, excluded
    if provider != "xfield" or not available:
        return "disabled", "model_disabled", excluded
    if model == CHARACTER_SWAP and kind == "video":
        return "simulation_only", "simulation_only", excluded
    if model not in adapter.maps:
        return "unmapped", "model_unmapped", excluded
    _, reason = adapter._support(model, entry, kind)
    if reason == "UNSUPPORTED_MODEL":
        return "disabled", "model_disabled", excluded
    if reason == "UNSUPPORTED_SCHEMA":
        return "mismatch", "schema_mismatch", excluded
    return "match", None, excluded


def _price_present(candidates):
    # Presence only: zero is data, and no catalog value establishes a payable tariff.
    for _, value in candidates:
        if isinstance(value, str):
            value = value.strip()
        if type(value) is not bool and value not in (None, "", {}, []):
            return True
    return False


def _inspect_model(adapter, model, entry, kind):
    schema, source = catalog_schema(entry)
    candidates = price_candidates(entry)
    state, reason, excluded = _state(adapter, model, entry, kind, schema, source)
    result = dict(id=model, state=state, reason=reason, excluded=excluded, schema=_shape(schema, root=True),
                  schema_source=source, price_present=_price_present(candidates))
    price, price_reason = inspect_price(candidates)
    # The display projection intentionally drops constants, patterns and other
    # constraints. Only independent, simple controls can drive an estimate.
    if state == "invalid":
        result["rates_only"] = True
    elif price is not None:
        props = schema["properties"]
        duration = props.get("duration", {})
        lower, upper = duration_limits(model)
        controls = result["schema"]["properties"]
        seconds = controls.get("duration", {})
        minimum, maximum = seconds.get("minimum"), seconds.get("maximum")
        sizes = controls.get("resolution", {}).get("enum", [])
        common = SCHEMA_ANNOTATIONS | {"type", "default"}
        if (schema.keys() & {"oneOf", "anyOf", "allOf", "const", "enum"}
                or "num_images" in props and not Draft202012Validator(props["num_images"]).is_valid(1)
                or duration.keys() - common - {"minimum", "maximum"}
                or price.unit == "second" and (duration.get("type") not in ("integer", "number") or type(minimum) is not int
                                               or type(maximum) is not int or not lower <= minimum <= maximum <= upper
                                               or "default" in duration and not minimum <= seconds.get("default", 0) <= maximum)
                or "" not in price.rates and (price.rates.keys().isdisjoint(sizes)
                                              or "default" in props["resolution"] and props["resolution"]["default"] not in sizes)
                or props.get("resolution", {}).keys() - common - {"enum"}
                or props.get("resolution", {}).get("type", "string") != "string"):
            result["rates_only"] = True
    if price is not None and price.expires_at is not None and price.expires_at <= adapter.now():
        result["price_expired"] = True
    elif price is not None:
        result["price"] = price.display()
        if price.expires_at is not None:
            result["price_until"] = price.expires_at
    elif candidates:
        result["price_shape"] = price_shape(candidates)
        result["price_reason"] = price_reason
    return result


def _connection_error(exc):
    if isinstance(exc, transport.DNSFailure):
        return "dns"
    if isinstance(exc, transport.TLSFailure):
        return "tls"
    return "network"


def inspect_delivery(client, hosts, cancelled):
    """Only the validated profile supplies destinations. Never return the hostnames."""
    deadline = time.monotonic() + 15
    states = []
    for host in sorted(hosts):
        if cancelled():
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            states.extend(["unchecked"] * (len(hosts) - len(states)))
            break
        try:
            client.probe_delivery(host, timeout=min(5, remaining), cancelled=cancelled)
        except Fault as fault:
            if fault.code == "SESSION_ENDED":
                return None
            states.append("route")
        except OSError as exc:
            states.append(_connection_error(exc))
        except Exception:
            states.append("error")
        else:
            states.append("ok")
    return states


def inspect_catalog(adapter):
    """Return image, then video; never populate or fall back to adapter.cache."""
    result = []
    for kind in ("image", "video"):
        group = dict(kind=kind, state="error", models=[])
        result.append(group)
        # Only the dedicated Manual adapter with an in-memory credential may be used.
        if adapter.connection is not None:
            continue
        try:
            entries = adapter._read_catalog(kind)
        except Fault as fault:
            if fault.code == "CHECK_ACCESS":
                group["state"] = "denied"
            elif fault.code == "UNSAFE_ROUTE":
                group["reason"] = "route"
            continue
        except CatalogServerError:
            group["reason"] = "server"
            continue
        except (InvalidCatalogReply, transport.InvalidHTTPResponse, transport.InvalidJSONResponse):
            group["reason"] = "invalid"
            continue
        except OSError as exc:
            group["reason"] = _connection_error(exc)
            continue
        except Exception:
            # Don't expose exceptions or response details from the transport.
            continue
        group["state"] = "ok" if entries else "empty"
        group["models"] = [_inspect_model(adapter, model, entry, kind)
                           for model, entry in sorted(entries.items())]
    return result
