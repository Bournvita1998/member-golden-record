"""Store one export page, then rebuild the golden records it touched.

One request is one run and one transaction: a page lands completely or not at all.
"""
import json
import logging
import uuid
from collections import Counter
from datetime import datetime, timezone

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import logs
from . import normalize as n
from .merge import Version, group_blocks, merge

MAX_RECORDS = 1000


class BadDocument(ValueError):
    """The page wrapper is unusable, so nothing in it was read."""


def ingest(pool, tenant: str, source: str, kind: str, doc: dict) -> dict:
    run = {"id": uuid.uuid4(), "tenant_id": tenant, "source": source, "kind": kind,
           "started_at": datetime.now(timezone.utc)} | envelope(kind, doc)
    try:
        with pool.connection() as conn:
            # One writer per tenant, so two overlapping replays cannot interleave.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [tenant])
            store = store_members if kind == "members" else store_claims
            counts, report = store(conn, run, doc["data"])
            saved = save_run(conn, run | counts, "completed", report)
    except Exception as exc:
        with pool.connection() as conn:
            save_run(conn, run | {"received": len(doc["data"])}, "failed", {}, type(exc).__name__)
        logs.event("ingest_failed", logging.ERROR, run_id=run["id"], error=type(exc).__name__)
        raise
    logs.event("ingest_completed", run_id=run["id"], tenant=tenant, kind=kind, page=run["page"], **counts, **report)
    if any(report.get("safety", {}).values()):
        logs.event("ALERT_unsafe_contactable_members", logging.CRITICAL, run_id=run["id"], **report["safety"])
    return saved


def envelope(kind: str, doc: dict) -> dict:
    data = doc.get("data")
    if not isinstance(data, list):
        raise BadDocument("'data' must be a list")
    if len(data) > MAX_RECORDS:
        raise BadDocument(f"send at most {MAX_RECORDS} records per request")
    if kind == "claims":
        return {"snapshot_date": None, "page": None, "total_pages": None}
    snapshot, page, total = n.iso_date(doc.get("snapshot_date")), doc.get("page"), doc.get("total_pages")
    if snapshot is None or type(page) is not int or type(total) is not int or not 1 <= page <= total <= 1_000_000:
        raise BadDocument("a members page needs snapshot_date, page and total_pages")
    return {"snapshot_date": snapshot, "page": page, "total_pages": total}


def save_run(conn: Connection, run: dict, status: str, report: dict, error: str | None = None) -> dict:
    row = {"received": 0, "accepted": 0, "unchanged": 0, "quarantined": 0} | run
    row |= {"status": status, "report": Jsonb(report), "error": error}
    columns = ", ".join(row)
    values = ", ".join(f"%({c})s" for c in row)
    return conn.cursor(row_factory=dict_row).execute(
        f"INSERT INTO ingest_run ({columns}) VALUES ({values}) RETURNING *", row
    ).fetchone()


def quarantine(conn: Connection, run: dict, payload, reason: str):
    body = json.dumps(payload, sort_keys=True)
    conn.execute(
        """INSERT INTO quarantine (tenant_id, source, kind, payload_hash, reason, payload, first_run_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
        [run["tenant_id"], run["source"], run["kind"], n.sha(body), reason, body, run["id"]],
    )


def storable(payload) -> str:
    """Canonical JSON that Postgres can hold."""
    try:
        body = n.canonical(payload)
        json.dumps(payload, ensure_ascii=False).encode()  # rejects broken Unicode
    except ValueError:
        raise n.BadRecord("not_valid_json") from None
    if "\\u0000" in body:
        raise n.BadRecord("contains_nul")
    return body


def store_members(conn: Connection, run: dict, records: list) -> tuple[dict, dict]:
    counts, seen, touched = Counter(received=len(records)), set(), set()
    for payload in records:
        try:
            mbr_id = n.member_id(payload, run["source"])
            digest = n.sha(storable(payload))
        except n.BadRecord as bad:
            quarantine(conn, run, payload, str(bad))
            counts["quarantined"] += 1
            continue
        # A known version seen in a later snapshot only moves its snapshot date forward.
        stored = conn.execute(
            """INSERT INTO raw_member AS r
                   (tenant_id, source, mbr_id, payload_hash, payload, snapshot_date, first_run_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id, source, mbr_id, payload_hash)
               DO UPDATE SET snapshot_date = excluded.snapshot_date
               WHERE r.snapshot_date < excluded.snapshot_date
               RETURNING first_run_id = %s""",
            [run["tenant_id"], run["source"], mbr_id, digest, Jsonb(payload), run["snapshot_date"],
             run["id"], run["id"]],
        ).fetchone()
        is_new = bool(stored and stored[0]) and (mbr_id, digest) not in seen
        counts["accepted" if is_new else "unchanged"] += 1
        seen.add((mbr_id, digest))
        if stored:
            touched.add(mbr_id)

    rebuild(conn, run["tenant_id"], run["source"], touched, actor=f"run:{run['id']}")
    ids = sorted({mbr_id for mbr_id, _ in seen})
    return numbers(counts), {
        "members": summary(conn, run["tenant_id"], run["source"], ids),
        "missing_pages": missing_pages(conn, run),
        "safety": safety(conn, run["tenant_id"], run["source"], ids),
    }


def store_claims(conn: Connection, run: dict, records: list) -> tuple[dict, dict]:
    counts, ids = Counter(received=len(records)), set()
    for payload in records:
        try:
            mbr_id = n.member_id(payload, run["source"])
            digest = n.sha(storable(payload))
            code, service_date = n.text(payload.get("code")), n.iso_date(payload.get("service_date"))
            if code is None or service_date is None:
                raise n.BadRecord("missing_code_or_service_date")
        except n.BadRecord as bad:
            quarantine(conn, run, payload, str(bad))
            counts["quarantined"] += 1
            continue
        added = conn.execute(
            """INSERT INTO raw_claim (tenant_id, source, mbr_id, payload_hash, code, service_date,
                                      received_date, payload, first_run_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            [run["tenant_id"], run["source"], mbr_id, digest, code.upper(), service_date,
             n.iso_date(payload.get("received_date")), Jsonb(payload), run["id"]],
        ).rowcount
        counts["accepted" if added else "unchanged"] += 1
        ids.add(mbr_id)
    known = conn.execute(
        "SELECT count(*) FROM golden_member WHERE tenant_id = %s AND source = %s AND mbr_id = ANY(%s)",
        [run["tenant_id"], run["source"], list(ids)],
    ).fetchone()[0]
    return numbers(counts), {"claims_for_unknown_members": len(ids) - known}


def numbers(counts: Counter) -> dict:
    return {k: counts[k] for k in ("received", "accepted", "unchanged", "quarantined")}


def rebuild(conn: Connection, tenant: str, source: str, ids, actor: str):
    """Recompute golden records from every stored version of each member."""
    versions, scope = {}, [tenant, source, list(ids)]
    for mbr_id, *version in conn.execute(
        """SELECT mbr_id, payload, payload_hash, snapshot_date FROM raw_member
           WHERE tenant_id = %s AND source = %s AND mbr_id = ANY(%s)""", scope
    ):
        versions.setdefault(mbr_id, []).append(Version(*version))
    before = {
        mbr_id: (digest, key, record)
        for mbr_id, digest, key, record in conn.execute(
            """SELECT mbr_id, golden_hash, match_key, record FROM golden_member
               WHERE tenant_id = %s AND source = %s AND mbr_id = ANY(%s)""", scope)
    }
    match_keys = set()
    for mbr_id, member_versions in versions.items():
        golden = merge(member_versions)
        digest = n.sha(n.canonical(golden))
        old_digest, old_key, old = before.get(mbr_id, (None, None, None))
        if digest == old_digest:
            continue
        match_keys |= {old_key, golden["match_key"]} - {None}
        f = golden["fields"]
        conn.execute(
            """INSERT INTO golden_member (tenant_id, source, mbr_id, record, golden_hash, care_manager, risk_tier,
                                          open_gaps, last_contact_at, opt_out, deceased, match_key, blocks, group_blocks)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '{}')
               ON CONFLICT (tenant_id, source, mbr_id) DO UPDATE SET
                   record = excluded.record, golden_hash = excluded.golden_hash,
                   care_manager = excluded.care_manager, risk_tier = excluded.risk_tier,
                   open_gaps = excluded.open_gaps, last_contact_at = excluded.last_contact_at,
                   opt_out = excluded.opt_out, deceased = excluded.deceased, match_key = excluded.match_key,
                   blocks = excluded.blocks, group_blocks = '{}'""",
            [tenant, source, mbr_id, Jsonb(golden), digest, f["care_manager"], f["risk_tier"],
             f["open_gaps"] or [], f["last_contact_at"], f["outreach_opt_out"], f["deceased"],
             golden["match_key"], golden["blocks"]],
        )
        changed = [k for k in f if old and old["fields"].get(k) != f[k]]
        audit(conn, tenant, "merge", actor, source, mbr_id,
              {"versions": len(member_versions), "from": old_digest, "to": digest, "changed_fields": changed})
    refresh_groups(conn, tenant, match_keys)


def refresh_groups(conn: Connection, tenant: str, match_keys):
    """Recompute duplicate holds for every member sharing one of these match keys."""
    groups = {}
    for key, source, mbr_id, blocks, last in conn.execute(
        """SELECT match_key, source, mbr_id, blocks, last_contact_at FROM golden_member
           WHERE tenant_id = %s AND match_key = ANY(%s)""", [tenant, list(match_keys)]
    ):
        groups.setdefault(key, []).append(
            {"key": f"{source}:{mbr_id}", "blocks": blocks, "last_contact_at": last})
    decided = dict(conn.execute(
        "SELECT match_key, members FROM distinct_decision WHERE tenant_id = %s AND match_key = ANY(%s)",
        [tenant, list(match_keys)]).fetchall())
    for key, group in groups.items():
        # A decision covers exactly the members reviewed. A new arrival reopens it.
        distinct = decided.get(key) == sorted(row["key"] for row in group)
        for ref, blocks in group_blocks(group, distinct).items():
            source, mbr_id = ref.split(":", 1)
            conn.execute(
                """UPDATE golden_member SET group_blocks = %s
                   WHERE tenant_id = %s AND source = %s AND mbr_id = %s AND group_blocks <> %s""",
                [blocks, tenant, source, mbr_id, blocks])


def audit(conn: Connection, tenant, event, actor, source=None, mbr_id=None, detail=None):
    conn.execute(
        "INSERT INTO audit_log (tenant_id, event, actor, source, mbr_id, detail) VALUES (%s, %s, %s, %s, %s, %s)",
        [tenant, event, actor, source, mbr_id, Jsonb(detail or {})])


def missing_pages(conn: Connection, run: dict) -> list[int]:
    """Pages of this snapshot not received yet. An export is complete when this is empty."""
    done = {p for (p,) in conn.execute(
        """SELECT page FROM ingest_run WHERE tenant_id = %s AND source = %s AND kind = 'members'
           AND status = 'completed' AND snapshot_date = %s""",
        [run["tenant_id"], run["source"], run["snapshot_date"]])}
    missing = sorted(set(range(1, run["total_pages"] + 1)) - done - {run["page"]})
    return missing[:20]


def summary(conn: Connection, tenant: str, source: str | None = None, ids: list | None = None) -> dict:
    """Consent and quality counts, for one page or the whole tenant."""
    where, args = scope(tenant, source, ids)
    total, contactable = conn.execute(
        f"SELECT count(*), count(*) FILTER (WHERE contactable) FROM golden_member g WHERE {where}", args).fetchone()
    blocked = dict(conn.execute(
        f"""SELECT b, count(*) FROM golden_member g, unnest(blocks || group_blocks) b
            WHERE {where} GROUP BY b ORDER BY b""", args).fetchall())
    flagged = dict(conn.execute(
        f"""SELECT i, count(*) FROM golden_member g, jsonb_array_elements_text(record->'data_issues') i
            WHERE {where} GROUP BY i ORDER BY i""", args).fetchall())
    return {"total": total, "contactable": contactable, "blocked": blocked, "data_issues": flagged}


def safety(conn: Connection, tenant: str, source: str | None = None, ids: list | None = None) -> dict:
    """Last year's two failures, checked against raw data rather than merge output. Both must be 0."""
    where, args = scope(tenant, source, ids)
    blocked = conn.execute(
        f"""SELECT count(*) FROM golden_member g WHERE {where} AND contactable AND EXISTS (
                SELECT 1 FROM raw_member r
                WHERE (r.tenant_id, r.source, r.mbr_id) = (g.tenant_id, g.source, g.mbr_id)
                AND (lower(btrim(r.payload->>'outreach_opt_out')) = ANY(%s)
                     OR btrim(coalesce(r.payload->>'deceased_date', '')) <> ''))""",
        args + [list(n.OPTED_OUT)]).fetchone()[0]
    duplicates = conn.execute(
        f"""SELECT count(*) FROM golden_member g WHERE {where} AND contactable AND EXISTS (
                SELECT 1 FROM golden_member o
                WHERE o.tenant_id = g.tenant_id AND o.match_key = g.match_key AND o.contactable
                AND (o.source, o.mbr_id) <> (g.source, g.mbr_id))
            AND NOT EXISTS (SELECT 1 FROM distinct_decision d
                WHERE d.tenant_id = g.tenant_id AND d.match_key = g.match_key)""", args).fetchone()[0]
    return {"contactable_but_blocked": blocked, "unreviewed_duplicates_both_contactable": duplicates}


def scope(tenant, source, ids):
    if ids is None:
        return "g.tenant_id = %s", [tenant]
    return "g.tenant_id = %s AND g.source = %s AND g.mbr_id = ANY(%s)", [tenant, source, ids]


def fingerprint(conn: Connection, tenant: str) -> str | None:
    """One hash over every golden record. Equal before and after a replay."""
    return conn.execute(
        """SELECT encode(sha256(convert_to(string_agg(
               source || mbr_id || golden_hash || array_to_string(group_blocks, ','), '|'
               ORDER BY source, mbr_id), 'UTF8')), 'hex')
           FROM golden_member WHERE tenant_id = %s""", [tenant]).fetchone()[0]
