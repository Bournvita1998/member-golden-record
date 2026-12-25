import json
from datetime import date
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


def today(client, headers=READER, **params):
    return client.get("/v1/worklist/today", params=params, headers=headers)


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


def test_whole_plan_list_is_20_callable_members(client):
    for p in PAGES:
        send(client, p)
    body = today(client).json()
    allowed = {m for members in CURRENT.values() for m in members}
    assert len(set(ids(body))) == 20 and set(ids(body)) <= allowed
    scores = [m["score"] for m in body["data"]]
    assert scores == sorted(scores, reverse=True)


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
    text = client.get("/today", params={"care_manager": ""}, headers=ADMIN).text
    assert "Whole plan" in text and "&lt;script&gt;x" in text and "<script>" not in text
