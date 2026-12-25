import json
import random
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from app import ingest
from app.main import app
from tests.conftest import ADMIN, CLAIMS, OTHER, PAGES, READER, page, send, status
from tests.test_merge import BASE


def member(client, mbr_id="SYN-M-000001", headers=ADMIN):
    return client.get(f"/v1/members/{mbr_id}", headers=headers)


def everything(client):
    s = status(client)
    return {k: s[k] for k in ("members", "claims", "quarantined", "safety", "fingerprint")}


def test_export_loads_and_reconciles(client):
    runs = [send(client, p).json() for p in PAGES]
    assert [r["accepted"] for r in runs] == [50, 50, 12]
    assert all(r["started_at"].endswith(("Z", "+00:00")) for r in runs)
    assert [r["report"]["missing_pages"] for r in runs] == [[2, 3], [3], []]
    assert send(client, CLAIMS, "claims").json()["accepted"] == 4
    s = everything(client)
    assert s["members"]["total"] == 112
    assert s["members"]["blocked"]["opted_out"] == 16
    assert s["members"]["blocked"]["deceased"] == 3
    assert s["members"]["data_issues"]["blank_opt_out"] == 18
    assert s["safety"] == {"contactable_but_blocked": 0, "unreviewed_duplicates_both_contactable": 0}


def test_replayed_and_shuffled_pages_change_nothing(client):
    for p in PAGES:
        send(client, p)
    send(client, CLAIMS, "claims")
    before = everything(client)
    for seed in range(3):
        rng = random.Random(seed)
        for p in rng.sample(PAGES, 3):
            run = send(client, p | {"data": rng.sample(p["data"], len(p["data"]))}).json()
            assert (run["accepted"], run["unchanged"]) == (0, len(p["data"]))
        assert send(client, CLAIMS, "claims").json()["unchanged"] == 4
    assert everything(client) == before


def test_arrival_order_across_snapshots_does_not_matter(client):
    docs = [
        page(BASE | {"care_manager": "A"}, snapshot="2026-12-16"),
        page(BASE | {"care_manager": "B"}, snapshot="2026-12-17"),
        page(BASE | {"care_manager": "A"}, snapshot="2026-12-18"),  # changed back
        page(BASE | {"last_contact_at": "2026-01-01T00:00:00Z", "care_manager": "Stale"}, snapshot="2026-12-19"),
    ]
    seen = set()
    for seed in range(6):
        with app.state.pool.connection() as conn:
            conn.execute("TRUNCATE ingest_run, raw_member, golden_member")
        for doc in random.Random(seed).sample(docs, len(docs)):
            send(client, doc)
        assert member(client).json()["care_manager"] == "A"
        seen.add(status(client)["fingerprint"])
    assert len(seen) == 1


def test_concurrent_replays_do_not_duplicate(client):
    with ThreadPoolExecutor(6) as pool:
        runs = list(pool.map(lambda p: send(client, p).json(), PAGES * 4))
    assert sum(r["accepted"] for r in runs) == 112
    assert status(client)["members"]["total"] == 112


def test_overlapping_uploads_cannot_lose_an_opt_out(client, monkeypatch):
    # Without the tenant lock, each upload merges before seeing the other's version.
    rebuild = ingest.rebuild

    def slow_rebuild(*args, **kwargs):
        time.sleep(0.2)
        rebuild(*args, **kwargs)
        time.sleep(0.2)
    monkeypatch.setattr(ingest, "rebuild", slow_rebuild)
    docs = [page(BASE | {"outreach_opt_out": "Y"}), page(BASE | {"last_contact_at": "2026-12-01T00:00:00Z"})]
    for doc_order in (docs, docs[::-1]):
        with app.state.pool.connection() as conn:
            conn.execute("TRUNCATE ingest_run, raw_member, golden_member")
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(send, client, doc_order[0])
            time.sleep(0.05)
            second = pool.submit(send, client, doc_order[1])
            assert first.result().status_code == second.result().status_code == 201
        assert member(client).json()["not_contactable_because"] == ["opted_out"]


def test_same_record_twice_in_one_page_is_counted_once(client):
    run = send(client, page(BASE, BASE)).json()
    assert (run["received"], run["accepted"], run["unchanged"]) == (2, 1, 1)


def test_golden_records_rebuild_from_raw(client):
    for p in PAGES:
        send(client, p)
    before = status(client)["fingerprint"]
    with app.state.pool.connection() as conn:
        conn.execute("TRUNCATE golden_member")
        ids = [r[0] for r in conn.execute("SELECT DISTINCT mbr_id FROM raw_member")]
        ingest.rebuild(conn, "granite-peak", "northstar", ids, actor="test")
    assert status(client)["fingerprint"] == before


def test_stale_and_newer_records_cannot_clear_an_opt_out(client):
    send(client, page(BASE | {"outreach_opt_out": "TRUE"}))
    send(client, page(BASE | {"last_contact_at": "2026-01-01T00:00:00Z"}))
    send(client, page(BASE | {"last_contact_at": "2026-12-20T00:00:00Z"}, snapshot="2026-12-21"))
    found = member(client).json()
    assert not found["contactable"]
    assert found["not_contactable_because"] == ["opted_out"]


def test_blank_consent_blocks_until_a_readable_no_arrives(client):
    blank = BASE | {"outreach_opt_out": ""}
    send(client, page(blank))
    assert member(client).json()["not_contactable_because"] == ["consent_unknown"]
    for path in ("/v1/worklist", "/v1/worklist/today"):
        assert client.get(path, params={"care_manager": "Brooks T."}, headers=READER).json()["data"] == []
    send(client, page(blank | {"outreach_opt_out": "N"}, snapshot="2026-12-17"))
    assert member(client).json()["contactable"]


def test_database_refuses_a_contactable_opted_out_member(client):
    send(client, page(BASE | {"outreach_opt_out": "Y"}))
    with app.state.pool.connection() as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE golden_member SET blocks = '{}'")


def test_safety_check_reads_raw_data_not_merge_output(client):
    send(client, page(BASE | {"outreach_opt_out": "Y"}))
    with app.state.pool.connection() as conn:  # simulate a merge bug
        conn.execute("UPDATE golden_member SET blocks = '{}', opt_out = 'not_opted_out'")
    assert status(client)["safety"]["contactable_but_blocked"] == 1


def test_bad_records_are_quarantined_once_and_good_ones_kept(client):
    doc = page(BASE, {"first_name": "No ID"}, "text", BASE | {"mbr_id": "SYN-M-12"},
               BASE | {"mbr_id": "SYN-M-000002", "last_name": "a\u0000b"},
               BASE | {"mbr_id": "SYN-M-000003", "last_name": "\ud800"})
    # json= would refuse the broken surrogate, so send it escaped.
    for expected in (1, 0):
        run = client.post("/v1/ingest-runs?kind=members", content=json.dumps(doc), headers=ADMIN).json()
        assert (run["accepted"], run["quarantined"]) == (expected, 5)
    assert status(client)["quarantined"] == 5


def test_failed_page_leaves_nothing_behind(client, monkeypatch):
    def crash(*args, **kwargs):
        raise RuntimeError("SYN-M-000001 exploded")
    monkeypatch.setattr(ingest, "rebuild", crash)
    assert send(client, page(BASE)).status_code == 500
    monkeypatch.undo()
    assert status(client)["runs"][0]["status"] == "failed"
    assert send(client, page(BASE)).json()["accepted"] == 1


def test_suspected_duplicate_is_held_until_confirmed_distinct(client):
    twin = BASE | {"mbr_id": "SYN-M-000002", "last_contact_at": "2026-11-05T00:00:00Z"}
    send(client, page(BASE, twin))
    assert member(client).json()["not_contactable_because"] == ["possible_duplicate_on_hold"]
    assert member(client, "SYN-M-000002").json()["contactable"]
    [item] = client.get("/v1/review-queue", headers=ADMIN).json()
    url = f"/v1/review-queue/{item['review_id']}/confirm-distinct"
    assert client.post(url, json={"members": ["northstar:SYN-M-000001"]}, headers=ADMIN).status_code == 409
    assert client.post(url, json={"members": item["members"]}, headers=ADMIN).status_code == 200
    assert member(client).json()["contactable"]
    assert client.get("/v1/review-queue", headers=ADMIN).json() == []
    # A third match was not part of that decision, so the hold returns.
    send(client, page(BASE | {"mbr_id": "SYN-M-000003"}))
    assert not member(client).json()["contactable"]


def test_opt_out_arriving_later_blocks_the_suspected_duplicate_too(client):
    send(client, page(BASE))
    send(client, page(BASE | {"mbr_id": "SYN-M-000002", "outreach_opt_out": "1"}))
    assert member(client).json()["not_contactable_because"] == ["possible_duplicate_of_blocked_member"]


def test_claim_marks_gap_possibly_closed_and_shows_both_sources(client):
    send(client, page(BASE | {"open_gaps": ["GSD", "CBP"]}))
    claim = {"mbr_id": "SYN-M-000001", "code": "A1C-LAB", "service_date": "2026-10-18", "received_date": "2026-12-12"}
    send(client, {"data": [claim, claim | {"service_date": "2025-10-18"}]}, "claims")
    found = member(client).json()
    assert found["open_gaps"] == ["CBP", "GSD"]
    cbp, gsd = found["gaps"]
    assert (cbp["status"], gsd["status"]) == ("open", "possibly_closed")
    assert [s["source"] for s in gsd["sources"]] == ["member_record", "claim"]


def test_worklists_never_contain_a_blocked_member(client):
    for p in PAGES:
        send(client, p)
    raw = {r["mbr_id"]: r for p in PAGES for r in p["data"]}
    listed = 0
    for manager in {r["care_manager"] for r in raw.values()}:
        body = client.get("/v1/worklist", params={"care_manager": manager, "limit": 200}, headers=READER).json()
        assert body["callable"] == len(body["data"])
        for item in body["data"]:
            r = raw[item["mbr_id"]]
            assert r["outreach_opt_out"] in ("N", "no", "0") and r["deceased_date"] is None
            assert r["care_manager"] == manager
        listed += body["callable"]
    assert 0 < listed < 112


def test_search_filters_and_pages(client):
    for p in PAGES:
        send(client, p)
    params, ids = {"care_manager": "brooks t.", "gap": "gsd", "limit": 4}, []
    while True:
        body = client.get("/v1/members", params=params, headers=READER).json()
        ids += [m["mbr_id"] for m in body["data"]]
        if not body["next_after"]:
            break
        params["after"] = body["next_after"]
    expected = [r["mbr_id"] for p in PAGES for r in p["data"] if r["care_manager"] == "Brooks T." and "GSD" in r["open_gaps"]]
    assert ids == sorted(expected)


def test_tenants_are_isolated(client):
    send(client, page(BASE))
    assert member(client, headers=OTHER).status_code == 404
    assert status(client, OTHER)["members"]["total"] == 0
    send(client, page(BASE | {"care_manager": "Other"}), headers=OTHER)
    assert member(client).json()["care_manager"] == "Brooks T."


def test_auth(client):
    assert client.get("/v1/members").status_code == 401
    assert send(client, page(BASE), headers=READER).status_code == 403
    assert client.get("/admin", headers=READER).status_code == 403
    assert client.get("/admin", auth=("", "test-admin-key-0001")).status_code == 200


@pytest.mark.parametrize("doc", [{}, {"data": []}, {"data": {}, "page": 1}, page(BASE) | {"page": 2}])
def test_unusable_page_is_rejected(client, doc):
    assert send(client, doc).status_code == 422


def test_bare_url_opens_the_docs(client):
    response = client.get("/")
    assert (response.status_code, response.url.path) == (200, "/docs")


def test_health(client):
    assert client.get("/healthz").status_code == client.get("/readyz").status_code == 200
    assert "golden_members 0" in client.get("/metrics").text


def test_logs_never_contain_member_data(client, capfd, monkeypatch):
    from app import logs
    logs.setup()
    for p in PAGES:
        send(client, p)
    record = PAGES[0]["data"][0]
    member(client, record["mbr_id"])
    member(client, "SYN-M-999999")
    client.get(f"/no/such/{record['mbr_id']}")

    def crash(*args, **kwargs):
        raise RuntimeError(f"row {record['mbr_id']} {record['last_name']}")
    monkeypatch.setattr(ingest, "rebuild", crash)
    send(client, page(BASE))
    out = "".join(capfd.readouterr())
    assert '"event": "ingest_failed"' in out
    assert "SYN-M-" not in out and "555-" not in out
    for r in (r for p in PAGES for r in p["data"]):
        assert r["last_name"] not in out


def test_member_reads_and_merges_are_audited(client):
    send(client, page(BASE))
    member(client, headers=READER)
    events = client.get("/v1/members/SYN-M-000001/audit", headers=ADMIN).json()
    assert [e["event"] for e in events] == ["member_read", "merge"]
    assert events[0]["actor"].startswith("key:")
