import itertools
from datetime import date, datetime, timezone

import pytest

from app import normalize as n
from app.merge import Version, group_blocks, merge

BASE = {
    "mbr_id": "SYN-M-000001", "first_name": "Ada", "last_name": "Test", "sex": "F", "birth_year": 1950,
    "preferred_language": "en", "phone": "(216) 555-0100", "care_manager": "Brooks T.", "risk_tier": 2,
    "open_gaps": ["CBP"], "last_contact_at": "2026-11-01T12:00:00Z", "last_contact_outcome": "voicemail",
    "outreach_opt_out": "N", "deceased_date": None,
}


def version(snapshot=date(2026, 12, 16), **changes):
    payload = BASE | changes
    return Version(payload, n.sha(n.canonical(payload)), snapshot)


def test_newest_event_wins_across_offsets():
    # 20:00-05:00 is 01:00Z the next day, so it is later than 23:00Z.
    utc = version(last_contact_at="2026-11-01T23:00:00Z", care_manager="Old")
    offset = version(last_contact_at="2026-11-01T20:00:00-05:00", care_manager="New")
    result = merge([offset, utc])["fields"]
    assert result["care_manager"] == "New"
    assert result["last_contact_at"] == "2026-11-02T01:00:00+00:00"


def test_every_arrival_order_gives_the_same_record():
    versions = [
        version(risk_tier=1),
        version(risk_tier=3),  # same event time, so the tie-break decides
        version(last_contact_at="2026-10-01T08:00:00-06:00", outreach_opt_out="yes"),
        version(last_contact_at=None, last_contact_outcome=None, phone="N/A"),
    ]
    assert len({n.canonical(merge(list(p))) for p in itertools.permutations(versions)}) == 1


def test_blank_never_overwrites_but_empty_gap_list_does():
    old = version(last_contact_at="2026-10-01T00:00:00Z")
    new = version(care_manager="", phone="000-000-0000", open_gaps=[])
    result = merge([old, new])["fields"]
    assert result["care_manager"] == "Brooks T."
    assert result["phone"] == "(216) 555-0100"
    assert result["open_gaps"] == []


@pytest.mark.parametrize("raw", ["Y", "yes", "TRUE", "1", " Yes ", True, 1])
def test_every_opt_out_coding_blocks(raw):
    assert merge([version(outreach_opt_out=raw)])["blocks"] == ["opted_out"]


@pytest.mark.parametrize("raw", ["", None, "  ", "maybe"])
def test_blank_or_unreadable_consent_is_not_contactable(raw):
    assert merge([version(outreach_opt_out=raw)])["blocks"] == ["consent_unknown"]


@pytest.mark.parametrize("raw", ["N", "no", "0", "FALSE", False, 0])
def test_every_negative_coding_is_contactable(raw):
    assert merge([version(outreach_opt_out=raw)])["blocks"] == []


@pytest.mark.parametrize("when", ["2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z"])
def test_no_ingest_clears_an_opt_out(when):
    opted_out = version(outreach_opt_out="Y")
    assert merge([opted_out, version(last_contact_at=when)])["blocks"] == ["opted_out"]


@pytest.mark.parametrize("raw", ["2026-11-13", "sometime in November"])
def test_any_death_report_blocks_even_if_older_or_unreadable(raw):
    old = version(last_contact_at="2026-01-01T00:00:00Z", deceased_date=raw)
    assert merge([old, version()])["blocks"] == ["deceased"]


def test_future_event_time_does_not_beat_a_real_one():
    future = version(last_contact_at="2026-12-25T06:00:00Z", care_manager="Wrong")
    assert merge([future, version()])["fields"]["care_manager"] == "Brooks T."
    assert "future_event_time" in merge([future])["data_issues"]


@pytest.mark.parametrize("raw", ["not a date", "2026-11-05T10:00:00"])
def test_unreadable_or_offsetless_time_is_flagged_and_sorts_last(raw):
    bad = version(last_contact_at=raw, care_manager="Wrong")
    assert merge([bad, version()])["fields"]["care_manager"] == "Brooks T."
    assert "unreadable_event_time" in merge([bad])["data_issues"]


def test_provenance_names_the_deciding_version():
    opted_out = version(last_contact_at="2026-01-01T00:00:00Z", outreach_opt_out="yes")
    p = merge([version(), opted_out])["provenance"]["outreach_opt_out"]
    assert (p["raw_value"], p["rule"]) == ("yes", "most_restrictive")
    assert p["payload_hash"] == opted_out.payload_hash[:12]


def row(key, blocks=(), last=None):
    return {"key": key, "blocks": list(blocks), "last_contact_at": last}


def test_suspected_duplicates_leave_one_callable_row():
    recent = datetime(2026, 11, 1, tzinfo=timezone.utc)
    held = group_blocks([row("a"), row("b", last=recent)], confirmed_distinct=False)
    assert held == {"a": ["possible_duplicate_on_hold"], "b": []}


def test_opt_out_on_one_suspected_duplicate_blocks_both():
    held = group_blocks([row("a", ["opted_out"]), row("b")], confirmed_distinct=False)
    assert held["b"] == ["possible_duplicate_of_blocked_member"]


def test_confirmed_distinct_members_are_released():
    assert group_blocks([row("a", ["opted_out"]), row("b")], confirmed_distinct=True) == {"a": [], "b": []}
