"""Canonical JSON and hashing.

Everything that hashes or compares payloads byte-for-byte goes through here.
"""

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

# Percentages and exposure values are kept to 4 decimal places (DuckDB DECIMAL(7,4)).
DECIMAL_QUANTUM = Decimal("0.0001")
# Exact built-in types written as they are (not their subclasses, which the general
# checks below take).
_NATIVE = frozenset({str, int, bool, float})


def quantize(value: Decimal) -> Decimal:
    return value.quantize(DECIMAL_QUANTUM)


def _normalise(obj: Any) -> Any:
    # The exact built-in types first, as they come most often: a memo of a large
    # group is a few hundred thousand of them (Step 23). Each gives what the
    # general checks below would.
    kind = type(obj)
    if kind in _NATIVE or obj is None:
        return obj
    if kind is dict:
        return {
            key if type(key) is str else str(key): value
            if type(value) in _NATIVE or value is None
            else _normalise(value)
            for key, value in obj.items()
        }
    if kind is list:
        return [
            value if type(value) in _NATIVE or value is None else _normalise(value)
            for value in obj
        ]
    if isinstance(obj, BaseModel):
        return _normalise(obj.model_dump())
    if isinstance(obj, Decimal):
        return str(quantize(obj))
    if isinstance(obj, date | datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(key): _normalise(value) for key, value in obj.items()}
    if isinstance(obj, list | tuple):
        return [_normalise(value) for value in obj]
    if obj is None or isinstance(obj, str | int | float | bool):
        return obj
    raise TypeError(f"Cannot serialise {type(obj).__name__} to canonical JSON")


def canonical_json(obj: Any) -> bytes:
    """Sorted keys, no whitespace, UTF-8. `Decimal` is written as a 4-place string."""
    return json.dumps(
        _normalise(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sha256_hex(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


def _native_default(obj: Any) -> Any:
    # Only a value that is not JSON comes here; it is normalised as canonical_json would.
    return _normalise(obj)


def canonical_json_native(obj: Any) -> bytes:
    """`canonical_json` of a value that is already JSON: the same bytes, without the walk.

    For what `json.loads` returns or a model dumps in JSON mode (Step 23): every
    key is a string and every value a JSON type, which is exactly what the walk
    would make of it. A value of another type is still normalised, through
    `default`; a key that is not a string is not, so the caller must hold JSON.
    An audit event of a large group's screen is ten megabytes, and is written and
    hashed several times.
    """
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=_native_default,
    ).encode("utf-8")


def sha256_native(obj: Any) -> str:
    """`sha256_hex` of a value that is already JSON (`canonical_json_native`)."""
    return hashlib.sha256(canonical_json_native(obj)).hexdigest()


def short_id(parts: list[Any]) -> str:
    """Deterministic 16-hex-character id from a list of parts."""
    return sha256_hex(parts)[:16]
