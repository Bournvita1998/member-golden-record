"""Rank the members a care manager can call."""
import csv
from datetime import date, datetime
from pathlib import Path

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


# --- Today's 20: the same members, with a score that doubles near a cutoff ---

CUTOFFS_FILE = Path(__file__).parent.parent / "data" / "measure_cutoffs.csv"
URGENT_DAYS = 30


def load_cutoffs(path: Path = CUTOFFS_FILE) -> dict[str, date]:
    """Last workable date to close each measure."""
    with open(path, newline="") as f:
        return {r["measure"].strip().upper(): date.fromisoformat(r["closure_cutoff"].strip())
                for r in csv.DictReader(f)}


def days_left(measure: str, cutoffs: dict[str, date], snapshot: date) -> int | None:
    return (cutoffs[measure] - snapshot).days if measure in cutoffs else None


def is_urgent(days: int | None) -> bool:
    """Under 30 days away. A cutoff that has passed is not urgent: the gap can no longer close."""
    return days is not None and 0 <= days < URGENT_DAYS


def base_score(fields: dict) -> int:
    """Puts members in the same order as the current list: risk tier first, then open gaps."""
    return 10 * risk(fields["risk_tier"]) + len(fields["open_gaps"] or [])


def today_score(fields: dict, cutoffs: dict[str, date], snapshot: date) -> int:
    """Doubled once per member, however many of their gaps are urgent."""
    urgent = any(is_urgent(days_left(g, cutoffs, snapshot)) for g in fields["open_gaps"] or [])
    return base_score(fields) * (2 if urgent else 1)


# Today's 20 is filtered and ranked in the database, so a full panel never loads into memory.
# LEFT_OUT mirrors exclusions(), and TODAY_ORDER mirrors priority_key() with today_score().
LEFT_OUT = """(blocks || group_blocks
    || CASE WHEN cardinality(open_gaps) = 0 THEN ARRAY['no_open_gaps'] ELSE '{}' END
    || CASE WHEN record->'fields'->>'phone' IS NULL THEN ARRAY['no_usable_phone'] ELSE '{}' END)"""
TODAY_ORDER = f"""coalesce(record->'fields'->>'last_contact_outcome' = 'wrong_number', false),
    (10 * coalesce({'risk_tier' if HIGHEST_TIER_IS_4 else '5 - risk_tier'}, 0) + cardinality(open_gaps))
        * CASE WHEN open_gaps && %(urgent)s::text[] THEN 2 ELSE 1 END DESC,
    last_contact_at NULLS FIRST, mbr_id COLLATE "C\""""
