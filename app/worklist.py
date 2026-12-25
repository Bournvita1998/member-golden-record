"""Rank the members a care manager can call. Pure functions, no I/O."""
from datetime import date, datetime

# ASSUMPTION: tier 4 is the highest risk. The field dictionary does not say, and
# the data shows no pattern. Applied when the list is read, so flipping it needs no re-ingest.
HIGHEST_TIER_IS_4 = True

PRIORITY_RULE = [
    "phone not known to be wrong",
    f"risk tier ({'4' if HIGHEST_TIER_IS_4 else '1'} is highest)",
    "most open gaps",
    "longest since last contact (never contacted first)",
    "member ID",
]

# Claims that suggest a gap may be closed. A lab claim shows the test happened,
# not that the result met the target, so it never closes the gap by itself.
CLAIM_EVIDENCE = {"A1C-LAB": "GSD"}


def risk(tier: int | None) -> int:
    """0 for unknown, otherwise higher is riskier."""
    if tier is None:
        return 0
    return tier if HIGHEST_TIER_IS_4 else 5 - tier


def wrong_number(fields: dict) -> bool:
    return fields["last_contact_outcome"] == "wrong_number"


def priority_key(fields: dict, mbr_id: str) -> tuple:
    last = fields["last_contact_at"]
    return (wrong_number(fields), -risk(fields["risk_tier"]), -len(fields["open_gaps"] or []),
            datetime.fromisoformat(last).timestamp() if last else 0, mbr_id)


def exclusions(row: dict) -> list[str]:
    """Why this member is not on a call list. Empty means they are."""
    found = row["blocks"] + row["group_blocks"]
    if not row["record"]["fields"]["open_gaps"]:
        found.append("no_open_gaps")
    if row["record"]["fields"]["phone"] is None:
        found.append("no_usable_phone")
    return found


def reasons(fields: dict) -> list[str]:
    tier, gaps, last = fields["risk_tier"], fields["open_gaps"], fields["last_contact_at"]
    found = [f"risk tier {tier or 'unknown'}", f"{len(gaps)} open gap(s): {', '.join(gaps)}",
             f"last contact {last[:10]}" if last else "never contacted"]
    if wrong_number(fields):
        found.append("last call was a wrong number: verify the phone first")
    return found


def gap_status(record: dict, claims: list[dict]) -> list[dict]:
    """Each open gap, with what every source says about it."""
    seen = record["provenance"]["open_gaps"]
    result = []
    for measure in record["fields"]["open_gaps"] or []:
        evidence = [c for c in claims if CLAIM_EVIDENCE.get(c["code"]) == measure
                    and c["service_date"].year == date.fromisoformat(seen["snapshot_date"]).year]
        result.append({
            "measure": measure,
            "status": "possibly_closed" if evidence else "open",
            "sources": [{"source": "member_record", "says": "open", "as_of": seen["snapshot_date"]}]
            + [{"source": "claim", "says": "service received"} | c for c in evidence],
        })
    return result
