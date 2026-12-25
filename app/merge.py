"""Merge every stored version of one member into a golden record.

Pure functions. The result depends only on the set of versions, never on the
order they arrived in, so replays and late files cannot change the outcome.
"""
from datetime import date, datetime, timezone
from typing import NamedTuple

from . import normalize as n

NEVER = datetime.min.replace(tzinfo=timezone.utc)


class Version(NamedTuple):
    payload: dict
    payload_hash: str
    snapshot_date: date


FIELDS = {
    "first_name": n.text,
    "last_name": n.text,
    "sex": n.text,
    "birth_year": lambda v: n.whole_number(v, 1900, 2100),
    "preferred_language": n.text,
    "phone": n.phone,
    "care_manager": n.text,
    "risk_tier": lambda v: n.whole_number(v, 1, 4),
    "open_gaps": n.gaps,
}


def trusted_time(v: Version) -> datetime:
    """Event time used for ordering. Undated or future-dated versions sort last."""
    when = n.event_time(v.payload.get("last_contact_at"))
    return NEVER if when is None or n.is_future(when, v.snapshot_date) else when


def merge(versions: list[Version]) -> dict:
    newest_first = sorted(
        versions, key=lambda v: (trusted_time(v), v.snapshot_date, v.payload_hash), reverse=True
    )
    fields, provenance = {}, {}

    def record(field, value, version, rule):
        fields[field] = value
        provenance[field] = version and {
            "payload_hash": version.payload_hash[:12],
            "snapshot_date": version.snapshot_date.isoformat(),
            "event_time": version.payload.get("last_contact_at"),
            "raw_value": version.payload.get(field),
            "rule": rule,
        }

    # Newest usable value wins, per field. A blank never overwrites a value.
    for field, parse in FIELDS.items():
        winner = next((v for v in newest_first if parse(v.payload.get(field)) is not None), None)
        record(field, winner and parse(winner.payload.get(field)), winner, "newest_event_time")

    # Contact time and outcome describe one event, so they come from one version.
    contact = next((v for v in newest_first if n.event_time(v.payload.get("last_contact_at"))), None)
    when = contact and n.event_time(contact.payload["last_contact_at"])
    record("last_contact_at", when and when.isoformat(), contact, "newest_event_time")
    record("last_contact_outcome", contact and n.text(contact.payload.get("last_contact_outcome")),
           contact, "newest_event_time")

    # Opt-out and death: the most restrictive value ever seen wins, whatever its age.
    consent = [(v, n.opt_out(v.payload.get("outreach_opt_out"))) for v in newest_first]
    readable = [(v, c) for v, c in consent if c]
    v, status = next((x for x in readable if x[1] == "opted_out"), readable[0] if readable else (None, None))
    consent_status = status if status in ("opted_out", "not_opted_out") else "unknown"
    record("outreach_opt_out", consent_status, v, "most_restrictive")

    death = next((v for v in newest_first if n.text(v.payload.get("deceased_date"))), None)
    died = death and n.iso_date(death.payload["deceased_date"])
    record("deceased_date", died and died.isoformat(), death, "most_restrictive")
    fields["deceased"] = death is not None

    blocks = []
    if consent_status == "opted_out":
        blocks.append("opted_out")
    if fields["deceased"]:
        blocks.append("deceased")
    if consent_status == "unknown":
        blocks.append("consent_unknown")

    return {
        "fields": fields,
        "provenance": provenance,
        "blocks": blocks,
        "data_issues": issues(newest_first[0]),
        "match_key": match_key(fields),
    }


def issues(v: Version) -> list[str]:
    """Problems in the newest version. The record is kept, but flagged."""
    p, found = v.payload, []
    if n.phone(p.get("phone")) is None:
        found.append("unusable_phone")
    consent = n.opt_out(p.get("outreach_opt_out"))
    if consent in (None, "unreadable"):
        found.append("blank_opt_out" if consent is None else "unreadable_opt_out")
    when = n.event_time(p.get("last_contact_at"))
    if when and n.is_future(when, v.snapshot_date):
        found.append("future_event_time")
    if when is None and n.text(p.get("last_contact_at")):
        found.append("unreadable_event_time")
    if n.text(p.get("deceased_date")) and n.iso_date(p["deceased_date"]) is None:
        found.append("unreadable_deceased_date")
    for field in ("risk_tier", "birth_year", "open_gaps", "care_manager"):
        if FIELDS[field](p.get(field)) is None:
            found.append(f"missing_or_invalid_{field}")
    return found


def match_key(fields: dict) -> str | None:
    """Same name and birth year means a suspected duplicate. Hashed: it appears in URLs."""
    parts = [fields["first_name"], fields["last_name"], fields["birth_year"]]
    return n.sha("|".join(str(p).lower() for p in parts))[:16] if all(parts) else None


def group_blocks(group: list[dict], confirmed_distinct: bool) -> dict:
    """Extra blocks for rows that may be one person: {row key: [reasons]}.

    A block on one blocks all of them. Otherwise only one row stays callable.
    """
    result = {row["key"]: [] for row in group}
    if len(group) < 2 or confirmed_distinct:
        return result
    if any({"opted_out", "deceased"} & set(row["blocks"]) for row in group):
        for row in group:
            if not {"opted_out", "deceased"} & set(row["blocks"]):
                result[row["key"]] = ["possible_duplicate_of_blocked_member"]
        return result
    callable_rows = sorted(
        (r for r in group if not r["blocks"]),
        key=lambda r: (-r["last_contact_at"].timestamp() if r["last_contact_at"] else 0, r["key"]),
    )
    for row in callable_rows[1:]:
        result[row["key"]] = ["possible_duplicate_on_hold"]
    return result
