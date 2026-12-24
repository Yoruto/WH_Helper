"""OT-CJ-1 canonical JSON encoding, strict parsing, and content hashing."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from strategy_core.errors import TraderError

MAX_DEPTH = 32
MAX_JSON_INTEGER = 2_147_483_647


def _check(value: Any, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise TraderError("E_SCHEMA", "JSON nesting exceeds the protocol limit")
    if value is None or type(value) is bool:
        return
    if type(value) is int:
        if not 0 <= value <= MAX_JSON_INTEGER:
            raise TraderError("E_SCHEMA", "JSON integer is outside the protocol range")
        return
    if type(value) is str:
        if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise TraderError("E_SCHEMA", "JSON contains a non-scalar Unicode value")
        return
    if type(value) is list:
        for item in value:
            _check(item, depth + 1)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise TraderError("E_SCHEMA", "JSON object keys must be strings")
            _check(key, depth + 1)
            _check(item, depth + 1)
        return
    raise TraderError("E_SCHEMA", "JSON supports only protocol data types")


def _quoted(value: str) -> str:
    escaped = []
    for char in value:
        point = ord(char)
        if char == '"':
            escaped.append('\\"')
        elif char == "\\":
            escaped.append("\\\\")
        elif point < 32:
            escaped.append(f"\\u{point:04x}")
        else:
            escaped.append(char)
    return '"' + "".join(escaped) + '"'


def _canonical(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if type(value) is int:
        return str(value)
    if type(value) is str:
        return _quoted(value)
    if type(value) is list:
        return "[" + ",".join(_canonical(item) for item in value) + "]"
    return "{" + ",".join(_quoted(key) + ":" + _canonical(value[key]) for key in sorted(value)) + "}"


def canonical_bytes(value: Any) -> bytes:
    """Encode OT-CJ-1, including literal UTF-8 and uniform C0 escapes."""
    _check(value)
    return _canonical(value).encode("utf-8")


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise TraderError("E_SCHEMA", "Duplicate JSON object key")
        result[key] = value
    return result


def _integer(token: str) -> int:
    if token.startswith("-") or len(token) > 10:
        raise TraderError("E_SCHEMA", "JSON integer is outside the protocol range")
    value = int(token)
    if value > MAX_JSON_INTEGER:
        raise TraderError("E_SCHEMA", "JSON integer is outside the protocol range")
    return value


def _not_number(_token: str) -> None:
    raise TraderError("E_SCHEMA", "Floating point, exponent and non-finite JSON numbers are forbidden")


def strict_loads(raw: bytes | str) -> Any:
    """Parse protocol JSON without float coercion, duplicate keys or scalar repair."""
    if type(raw) not in {str, bytes}:
        raise TraderError("E_SCHEMA", "Expected UTF-8 JSON bytes")
    try:
        text = raw.decode("utf-8", errors="strict") if isinstance(raw, bytes) else raw
        if text.startswith("\ufeff"):
            raise TraderError("E_SCHEMA", "JSON BOM is forbidden")
        value = json.loads(
            text, object_pairs_hook=_pairs, parse_int=_integer, parse_float=_not_number, parse_constant=_not_number
        )
        _check(value)
        return value
    except TraderError:
        raise
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError, TypeError) as exc:
        raise TraderError("E_SCHEMA", "Malformed protocol JSON") from exc
