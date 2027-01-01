"""Writing FHIR JSON without losing decimal precision.

FHIR decimals keep their precision: a lab reporting 2.80 is saying something different from
2.8 (FHIR R4, datatypes: "the precision of the decimal value has significance"). Python's json
module would write the float 2.8, silently dropping the trailing zero. So numeric values are
carried as `Decimal` strings and written into the JSON exactly as received.
"""

from __future__ import annotations

import hashlib
import json
import re

_NOT_IN_ID = re.compile(r"[^A-Za-z0-9\-.]")
ID_MAX = 64          # FHIR R4 datatypes, id: 1 to 64 of A-Z a-z 0-9 - .


def resource_id(name: str) -> str:
    """A FHIR id for a record name. A name that fits is used as it is. One that is too long or
    holds other characters is shortened or cleaned, which can make two names alike, so it ends
    with a digest of the whole name: two records never share an id and overwrite each other."""
    cleaned = _NOT_IN_ID.sub("-", name)
    if cleaned == name and len(name) <= ID_MAX:
        return name
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    return f"{cleaned[:ID_MAX - len(digest) - 1]}-{digest}"


_MARK = "\ue000num\ue000"   # private-use characters: JSON leaves them as they are
_RAW = re.compile('"' + re.escape(_MARK) + r'(-?\d+(?:\.\d+)?)"')


class Decimal(str):
    """A number as text, written into JSON as a bare number with its digits unchanged."""


def fhir_decimal(raw: str) -> Decimal:
    """Turn a numeric string from HL7 (already checked as a number) into valid JSON number
    text without changing its value or precision: '+1' -> '1', '.5' -> '0.5', '5.' -> '5',
    '007.10' -> '7.10'."""
    text = raw.strip()
    sign = "-" if text.startswith("-") else ""
    text = text.lstrip("+-")
    whole, _, frac = text.partition(".")
    whole = whole.lstrip("0") or "0"
    return Decimal(f"{sign}{whole}.{frac}" if frac else f"{sign}{whole}")


def dumps(resource: dict, indent: int = 2) -> str:
    def mark(value):
        if isinstance(value, Decimal):
            return _MARK + value
        if isinstance(value, dict):
            return {k: mark(v) for k, v in value.items()}
        if isinstance(value, list):
            return [mark(v) for v in value]
        return value
    return _RAW.sub(r"\1", json.dumps(mark(resource), indent=indent, ensure_ascii=False))
