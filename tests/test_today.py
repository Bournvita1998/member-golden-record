import json
import random
from datetime import date, datetime
from pathlib import Path

import pytest

from app import worklist
from tests.conftest import ADMIN, OTHER, PAGES, READER, page, send
from tests.test_merge import BASE
from tests.test_worklist import fields

CUTOFFS = {"GSD": date(2027, 1, 12), "CBP": date(2027, 1, 5), "BCS-E": date(2027, 3, 9)}
SNAPSHOT = date(2026, 12, 16)
# Order of the live list before Today's 20 existed.
CURRENT = json.loads(Path(__file__).with_name("current_worklists.json").read_text())


def today(client, headers=READER, care_manager="Brooks T."):
    return client.get("/v1/worklist/today", params={"care_manager": care_manager}, headers=headers)


def ids(body):
    return [m["mbr_id"] for m in body["data"]]


def test_cutoffs_file_is_the_one_supplied():
    assert worklist.load_cutoffs() == CUTOFFS


@pytest.mark.parametrize("days, urgent", [(30, False), (29, True), (0, True), (-1, False), (None, False)])
def test_only_under_30_days_and_not_yet_passed_is_urgent(days, urgent):
    assert worklist.is_urgent(days) is urgent


def test_score_doubles_once_even_with_two_urgent_gaps():
    score = lambda *gaps: worklist.today_score(fields(tier=3, gaps=gaps), CUTOFFS, SNAPSHOT)
    assert score("BCS-E") == 31
    assert score("CBP") == 62
    assert score("CBP", "GSD") == 64
    assert score("UNKNOWN") == 31


def test_current_list_is_unchanged(client):
    for p in PAGES:
        send(client, p)
    for manager, expected in CURRENT.items():
        body = client.get("/v1/worklist", params={"care_manager": manager, "limit": 200}, headers=READER).json()
        assert ids(body) == expected


def test_weighting_off_matches_the_current_list(client, monkeypatch):
    monkeypatch.setenv("DEADLINE_WEIGHTING", "off")
    for p in PAGES:
        send(client, p)
    for manager, expected in CURRENT.items():
        body = today(client, care_manager=manager).json()
        assert ids(body) == expected[:20]
        assert all(m["score"] == m["base_score"] for m in body["data"])


def test_known_member_is_doubled(client):
    for p in PAGES:
        send(client, p)
    first = today(client, care_manager="Brooks T.").json()["data"][0]
    assert (first["mbr_id"], first["base_score"], first["score"]) == ("SYN-M-607142", 43, 86)
    assert first["reasons"][-1] == "score doubled: CBP cutoff in 20 days, GSD cutoff in 27 days"
    assert {g["measure"]: g["days_left"] for g in first["gaps"]} == {"BCS-E": 83, "CBP": 20, "GSD": 27}


def test_each_care_manager_gets_their_own_callable_members(client):
    for p in PAGES:
        send(client, p)
    for manager, expected in CURRENT.items():
        body = today(client, care_manager=manager).json()
        assert set(ids(body)) == set(expected)  # all have under 20, so weighting drops nobody
        keys = [(m["last_contact_outcome"] == "wrong_number", -m["score"]) for m in body["data"]]
        assert keys == sorted(keys)


def test_large_panel_matches_an_independent_ranking(client):
    rng, records = random.Random(7), []
    for i in range(600):
        records.append(BASE | {
            "mbr_id": f"SYN-M-3{i:05}", "last_name": f"N{i}", "care_manager": rng.choice(["Brooks T.", "brooks t."]),
            "risk_tier": rng.choice([1, 2, 3, 4, None]), "phone": rng.choice(["(216) 555-0100", "(216) 555-0101", "N/A"]),
            "open_gaps": rng.sample(["CBP", "GSD", "BCS-E"], rng.randint(0, 3)),
            "last_contact_at": rng.choice([None, "2026-11-01T12:00:00Z", "2026-11-01T08:00:00-05:00"]),
            "last_contact_outcome": rng.choice(["reached", "wrong_number", None]),
            "outreach_opt_out": rng.choice(["N", "N", "Y", ""])})
    send(client, page(*records))

    def key(r):
        base = 10 * (r["risk_tier"] or 0) + len(r["open_gaps"])
        last = r["last_contact_at"]
        wrong = last is not None and r["last_contact_outcome"] == "wrong_number"
        return (wrong, -base * (2 if {"CBP", "GSD"} & set(r["open_gaps"]) else 1),
                datetime.fromisoformat(last).timestamp() if last else 0, r["mbr_id"])
    allowed = [r for r in records if r["outreach_opt_out"] == "N" and r["phone"] != "N/A" and r["open_gaps"]]
    body = today(client).json()
    assert ids(body) == [r["mbr_id"] for r in sorted(allowed, key=key)][:20]
    current = client.get("/v1/worklist", params={"care_manager": "Brooks T."}, headers=READER).json()
    assert [body[k] for k in ("panel_size", "callable", "excluded")] == [current[k] for k in ("panel_size", "callable", "excluded")]


def test_list_stops_at_20_and_weighting_decides_who_is_on_it(client):
    urgent = [BASE | {"mbr_id": f"SYN-M-1000{i:02}", "last_name": f"U{i}"} for i in range(20)]
    later = [BASE | {"mbr_id": f"SYN-M-2000{i:02}", "last_name": f"L{i}", "risk_tier": 3, "open_gaps": ["BCS-E"]} for i in range(5)]
    send(client, page(*later, *urgent))
    body = today(client).json()
    assert (body["callable"], len(body["data"])) == (25, 20)
    assert set(ids(body)) == {m["mbr_id"] for m in urgent}  # tier 2 doubled is 42, tier 3 is 31


def test_short_list_explains_itself(client):
    send(client, page(BASE, BASE | {"mbr_id": "SYN-M-000002", "last_name": "B", "outreach_opt_out": ""},
                      BASE | {"mbr_id": "SYN-M-000003", "last_name": "C", "phone": "N/A", "deceased_date": "2026-11-01"},
                      BASE | {"mbr_id": "SYN-M-000004", "last_name": "D", "care_manager": None}))
    body = today(client).json()
    assert (body["panel_size"], body["callable"]) == (3, 1)
    assert body["excluded"] == {"consent_unknown": 1, "deceased": 1, "no_usable_phone": 1}
    overview = client.get("/today", headers=READER).text
    assert "1 consent unknown" in overview and "No care manager" in overview


def test_care_manager_is_required(client):
    assert client.get("/v1/worklist/today", headers=READER).status_code == 422


def test_urgency_never_overrides_consent(client):
    send(client, page(BASE | {"risk_tier": 4, "outreach_opt_out": "Y"}, BASE | {"mbr_id": "SYN-M-000002", "last_name": "Other"}))
    assert ids(today(client).json()) == ["SYN-M-000002"]


def test_days_count_from_the_latest_snapshot(client):
    send(client, page(BASE))
    assert today(client).json()["data"][0]["gaps"][0]["days_left"] == 20
    send(client, page(BASE, snapshot="2026-12-22"))
    assert today(client).json()["data"][0]["gaps"][0]["days_left"] == 14


def test_bad_cutoffs_file_does_not_touch_the_current_list(client, monkeypatch, tmp_path):
    send(client, page(BASE))
    bad = tmp_path / "bad.csv"
    bad.write_text("measure,closure_cutoff\nCBP,soon\n")
    monkeypatch.setattr(worklist.load_cutoffs, "__defaults__", (bad,))
    assert today(client).status_code == 503
    assert client.get("/v1/worklist", params={"care_manager": "Brooks T."}, headers=READER).status_code == 200


def test_page_escapes_and_needs_a_key(client):
    send(client, page(BASE | {"last_name": "<script>x"}))
    assert client.get("/today").status_code == 401
    assert today(client, headers=OTHER).status_code == 404
    text = client.get("/today", params={"care_manager": "brooks t."}, headers=ADMIN).text
    assert "20: Brooks T." in text and "&lt;script&gt;x" in text and "<script>" not in text
