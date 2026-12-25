"""Turn raw export values into comparable ones. Pure functions, no I/O."""
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone

# One entry per feed. A new feed adds its ID format here.
SOURCES = {"northstar": re.compile(r"SYN-M-\d{6}")}

OPTED_OUT = {"y", "yes", "true", "t", "1"}
NOT_OPTED_OUT = {"n", "no", "false", "f", "0"}


class BadRecord(ValueError):
    """The record cannot be attributed to a member, so it goes to quarantine."""


def canonical(payload) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def text(value) -> str | None:
    """Trimmed text, or None when blank. Blank means unknown."""
    if value is None:
        return None
    return " ".join(str(value).split()) or None


def member_id(payload, source: str) -> str:
    if not isinstance(payload, dict):
        raise BadRecord("not_an_object")
    mbr_id = (text(payload.get("mbr_id")) or "").upper()
    if not SOURCES[source].fullmatch(mbr_id):
        raise BadRecord("invalid_mbr_id")
    return mbr_id


def opt_out(value) -> str | None:
    """'opted_out', 'not_opted_out', 'unreadable', or None when blank."""
    v = text(value)
    if v is None:
        return None
    if v.lower() in OPTED_OUT:
        return "opted_out"
    return "not_opted_out" if v.lower() in NOT_OPTED_OUT else "unreadable"


def event_time(value) -> datetime | None:
    """UTC time, or None when blank, unreadable or missing its offset."""
    try:
        parsed = datetime.fromisoformat(text(value) or "")
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def is_future(when: datetime, snapshot: date) -> bool:
    """Later than the snapshot day could end in any timezone we receive."""
    midnight = datetime(snapshot.year, snapshot.month, snapshot.day, tzinfo=timezone.utc)
    return when > midnight + timedelta(hours=36)


def iso_date(value) -> date | None:
    try:
        return date.fromisoformat(text(value) or "")
    except ValueError:
        return None


def phone(value) -> str | None:
    """Ten-digit US number, or None for placeholders and truncated values."""
    digits = re.sub(r"\D", "", text(value) or "")
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    if len(digits) != 10 or digits[0] in "01":
        return None
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


def whole_number(value, low: int, high: int) -> int | None:
    v = text(value) or ""
    return int(v) if re.fullmatch(r"[0-9]{1,4}", v) and low <= int(v) <= high else None


def gaps(value) -> list[str] | None:
    """Sorted measure codes. [] means no open gaps; None means unknown."""
    if not isinstance(value, list):
        return None
    return sorted({g.upper() for g in map(text, value) if g})
