"""Normalize load-file values and promote them to typed Document fields."""

from __future__ import annotations

import os
from datetime import datetime, timezone

# Typed metadata fields promote_record emits (structural fields excluded).
_METADATA_TARGETS = {
    "custodian", "date_sent", "date_received", "date_created", "date_modified",
    "file_hash_md5", "file_hash_sha256", "file_type", "file_name", "source_path",
    "source_party",
    "email_from", "email_to", "email_cc", "email_bcc", "email_subject",
    "family_id", "thread_id", "is_inclusive",
}
_STRUCTURAL_TARGETS = {"bates_begin", "bates_end", "page_count", "text_link", "native_link"}
_DATE_TARGETS = {"date_sent", "date_received", "date_created", "date_modified"}
_BOOL_TARGETS = {"is_inclusive"}

_DATE_FORMATS = [
    "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d",
    "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M", "%m/%d/%Y",
]


_TRUE = {"yes", "y", "true", "t", "1"}
_FALSE = {"no", "n", "false", "f", "0"}


def normalize_bool(value) -> bool | None:
    """Parse a load-file truthy string to a bool, or None if unrecognized."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    return None


def _as_utc(dt: datetime) -> datetime:
    # Naive load-file / PST times are treated as UTC, never as server-local time.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_date(value: str) -> datetime | None:
    if not isinstance(value, str):
        return None
    if not value.strip():
        return None
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+0000"
    for fmt in _DATE_FORMATS:
        try:
            return _as_utc(datetime.strptime(v, fmt))
        # OverflowError: an offset pushes a min/max sentinel date out of range.
        except (ValueError, OverflowError):
            continue
    # Fall back to RFC-822 / email header date parsing (e.g. "Mon, 20 Jul 2026 14:30:00 +0000").
    try:
        from email.utils import parsedate_to_datetime
        return _as_utc(parsedate_to_datetime(v))
    except Exception:
        pass
    # Last resort: ISO-8601 with fractional seconds, which strptime's formats
    # miss. PST items without transport headers get their date from
    # datetime.isoformat(), which emits microseconds whenever they are non-zero.
    # Tried after the formats above so their results are unchanged.
    try:
        return _as_utc(datetime.fromisoformat(v))
    except (ValueError, OverflowError):
        return None


def derive_file_type(name_or_path: str | None) -> str | None:
    if not name_or_path:
        return None
    ext = os.path.splitext(name_or_path)[1].lstrip(".").lower()
    return ext or None


def backfill_typed_fields(metadata: dict) -> dict:
    """Derive typed metadata fields from an existing metadata_ dict using the
    alias dictionary only (deterministic; no AI)."""
    from app.services.field_mapping import match_aliases
    mapping = match_aliases(list(metadata.keys()))
    typed, _ = promote_record(metadata, mapping)
    return typed


def promote_record(record: dict, field_mapping: dict[str, str]) -> tuple[dict, dict]:
    """Return (typed_fields, leftover_metadata).

    typed_fields: canonical metadata field -> normalized value (dates parsed).
    leftover_metadata: ALL non-empty source columns EXCEPT those consumed by a
    structural target — mapped-metadata originals are still kept here so nothing
    is lost.
    """
    typed: dict = {}
    for canon, source_col in field_mapping.items():
        if canon not in _METADATA_TARGETS:
            continue
        raw = (record.get(source_col) or "").strip()
        if not raw:
            continue
        if canon in _DATE_TARGETS:
            dt = normalize_date(raw)
            if dt is not None:
                typed[canon] = dt
        elif canon in _BOOL_TARGETS:
            b = normalize_bool(raw)
            if b is not None:
                typed[canon] = b
        elif canon == "file_type":
            typed[canon] = raw.lstrip(".").lower()[:50]
        else:
            typed[canon] = raw

    structural_cols = {
        source_col for canon, source_col in field_mapping.items()
        if canon in _STRUCTURAL_TARGETS
    }

    def _is_empty(v) -> bool:
        return v is None or (isinstance(v, str) and not v.strip())

    leftover = {
        k: v for k, v in record.items()
        if k not in structural_cols and not _is_empty(v)
    }
    return typed, leftover
