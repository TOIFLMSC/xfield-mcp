"""Read-only Manual catalog inspection. The result is not an importable profile."""
import re

from jsonschema.exceptions import SchemaError

from .common import Fault
from .live import _model_schema_properties

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")
_SCALAR_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", type(None): "null"}
_BOUNDS = ("minimum", "maximum", "multipleOf", "exclusiveMinimum", "exclusiveMaximum",
           "minItems", "maxItems", "minLength", "maxLength")


def _shape(node):
    """Project only schema structure from a catalog already bounded on ingestion."""
    if not isinstance(node, dict):
        return None
    shape = {key: node[key] for key in _BOUNDS if type(node.get(key)) in (int, float)}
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
    props = node.get("properties")
    if isinstance(props, dict):
        shape["properties"] = {key: _shape(child) or {} for key, child in props.items()
                               if isinstance(key, str) and _NAME.fullmatch(key)}
    required = node.get("required")
    if isinstance(required, list):
        shape["required"] = [key for key in required if isinstance(key, str) and _NAME.fullmatch(key)]
    if isinstance(node.get("items"), dict):
        shape["items"] = _shape(node["items"]) or {}
    for key in ("oneOf", "anyOf", "allOf"):
        if isinstance(node.get(key), list):
            shape[key] = [_shape(child) or {} for child in node[key] if isinstance(child, dict)]
    return shape or None


def _check_required_fields(node):
    properties = node.get("properties", {})
    if node.get("additionalProperties") is False and set(node.get("required", ())) - properties.keys():
        raise ValueError
    for child in properties.values():
        _check_required_fields(child)
    if "items" in node:
        _check_required_fields(node["items"])
    for key in ("oneOf", "anyOf", "allOf"):
        for branch in node.get(key, ()):
            _check_required_fields(branch)


def _state(adapter, model, entry, kind):
    schema = entry.get("input_schema")
    provider, available = entry.get("provider", "xfield"), entry.get("available", True)
    if not isinstance(provider, str) or type(available) is not bool or not isinstance(schema, dict):
        return "invalid"
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return "invalid"
    refs = {"image_url", "image_urls"} & properties.keys()
    if len(refs) > 1:
        return "invalid"
    ref_field = next(iter(refs), None)
    try:
        _model_schema_properties(schema, ref_field)
        _check_required_fields(schema)
    except (AttributeError, KeyError, OverflowError, RecursionError, TypeError, ValueError, SchemaError):
        return "invalid"
    if ref_field == "image_url" and properties[ref_field].get("type") != "string":
        return "invalid"
    if ref_field == "image_urls":
        reference = properties[ref_field]
        if reference.get("type") != "array" or reference["items"].get("type") != "string":
            return "invalid"
    if provider != "xfield" or not available:
        return "disabled"
    if model not in adapter.maps:
        return "unmapped"
    _, reason = adapter._support(model, entry, kind)
    return {None: "match", "UNSUPPORTED_MODEL": "disabled", "UNSUPPORTED_SCHEMA": "mismatch"}[reason]


def _price_present(entry):
    # Presence only: zero is data, and no catalog value establishes a payable tariff.
    for key in ("price", "pricing", "tariff"):
        value = entry.get(key)
        if isinstance(value, str):
            value = value.strip()
        if type(value) is not bool and value not in (None, "", {}, []):
            return True
    return False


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
            continue
        except Exception:
            # Don't expose exceptions or response details from the transport.
            continue
        group["state"] = "ok" if entries else "empty"
        group["models"] = [dict(id=model, state=_state(adapter, model, entry, kind),
                                schema=_shape(entry.get("input_schema")), price_present=_price_present(entry))
                           for model, entry in sorted(entries.items())]
    return result
