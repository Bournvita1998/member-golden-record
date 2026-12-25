"""HTTP API."""
import hashlib
import html
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import APIKeyHeader, HTTPBasic, HTTPBasicCredentials
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from . import ingest, logs, worklist
from .normalize import SOURCES


def load_keys() -> dict[str, dict]:
    """API_KEYS is 'key:tenant:role,...' where role is admin or reader."""
    keys = {}
    for entry in os.environ["API_KEYS"].split(","):
        key, tenant, role = entry.strip().split(":")
        if role not in ("admin", "reader") or len(key) < 16 or not tenant:
            raise ValueError("API_KEYS needs key:tenant:role, a role of admin or reader, and keys of 16+ characters")
        digest = hashlib.sha256(key.encode()).hexdigest()
        keys[digest] = {"tenant": tenant, "role": role, "actor": f"key:{digest[:8]}"}
    return keys


@asynccontextmanager
async def lifespan(app: FastAPI):
    logs.setup()
    app.state.keys = load_keys()
    with ConnectionPool(os.environ["DATABASE_URL"], min_size=1, max_size=10, timeout=10,
                        kwargs={"options": "-c timezone=UTC"}) as pool:
        pool.wait(timeout=30)
        with pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(1)")  # replicas may start together
            conn.execute(Path(__file__).with_name("schema.sql").read_text())
        app.state.pool = pool
        yield


app = FastAPI(title="Member golden record service", lifespan=lifespan)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Logs the route template, never the URL, because URLs contain member IDs.

    Errors are caught here so the server never prints a traceback quoting a row.
    """
    request.state.id, started, error = str(uuid.uuid4()), time.perf_counter(), None
    try:
        response = await call_next(request)
    except Exception as exc:
        error = type(exc).__name__
        response = JSONResponse({"detail": "internal error", "request_id": request.state.id}, 500)
    response.headers["X-Request-ID"] = request.state.id
    route = request.scope.get("route")
    logs.event("request", logging.ERROR if error else logging.INFO, request_id=request.state.id,
               method=request.method, route=getattr(route, "path", "unmatched"), status=response.status_code,
               ms=round((time.perf_counter() - started) * 1000, 1), error=error)
    return response


def caller(
    request: Request,
    api_key: Annotated[str | None, Depends(APIKeyHeader(name="X-API-Key", auto_error=False))],
    basic: Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))],
) -> dict:
    """The tenant comes from the key, so no request can name another tenant."""
    key = api_key or (basic.password if basic else "")
    found = request.app.state.keys.get(hashlib.sha256(key.encode()).hexdigest())
    if not found:
        raise HTTPException(401, "missing or unknown API key", {"WWW-Authenticate": "Basic"})
    return found


def admin(who: Annotated[dict, Depends(caller)]) -> dict:
    if who["role"] != "admin":
        raise HTTPException(403, "this needs an admin key")
    return who


def database(request: Request):
    with request.app.state.pool.connection() as conn:
        yield conn


Caller = Annotated[dict, Depends(caller)]
Admin = Annotated[dict, Depends(admin)]
Db = Annotated[object, Depends(database)]
Limit = Annotated[int, Query(ge=1, le=200)]


def known_source(source: str = "northstar") -> str:
    if source not in SOURCES:
        raise HTTPException(422, f"unknown source; expected one of {sorted(SOURCES)}")
    return source


Source = Annotated[str, Depends(known_source)]


def rows(conn, sql: str, args) -> list[dict]:
    return conn.cursor(row_factory=dict_row).execute(sql, args).fetchall()


@app.get("/", include_in_schema=False)
def home():
    return RedirectResponse("/docs")


# --- health ---

@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/readyz")
def readyz(request: Request):
    try:
        with request.app.state.pool.connection(timeout=2) as conn:
            conn.execute("SELECT 1 FROM golden_member LIMIT 1")
    except Exception:
        return JSONResponse({"status": "database unavailable"}, 503)
    return {"status": "ready"}


@app.get("/metrics", response_class=PlainTextResponse)
def metrics(conn: Db):
    """Totals across tenants. No tenant or member labels."""
    lines = []
    for status, count in conn.execute("SELECT status, count(*) FROM ingest_run GROUP BY status ORDER BY status"):
        lines.append(f'ingest_runs_total{{status="{status}"}} {count}')
    members, contactable = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE contactable) FROM golden_member").fetchone()
    dead = conn.execute("SELECT count(*) FROM quarantine").fetchone()[0]
    lines += [f"golden_members {members}", f"golden_members_contactable {contactable}", f"quarantined_records {dead}"]
    return "\n".join(lines) + "\n"


# --- ingestion ---

@app.post("/v1/ingest-runs", status_code=201)
def create_run(request: Request, who: Admin, source: Source,
               kind: Literal["members", "claims"], doc: Annotated[dict, Body()]):
    """Send one export page exactly as received. Sending it again changes nothing."""
    try:
        return ingest.ingest(request.app.state.pool, who["tenant"], source, kind, doc)
    except ingest.BadDocument as bad:
        raise HTTPException(422, str(bad)) from None


@app.get("/v1/ingest-runs")
def list_runs(who: Admin, conn: Db, limit: Limit = 50):
    return rows(conn, "SELECT * FROM ingest_run WHERE tenant_id = %s ORDER BY started_at DESC LIMIT %s",
                [who["tenant"], limit])


@app.get("/v1/ingest-runs/{run_id}")
def get_run(run_id: uuid.UUID, who: Admin, conn: Db):
    found = rows(conn, "SELECT * FROM ingest_run WHERE tenant_id = %s AND id = %s", [who["tenant"], run_id])
    if not found:
        raise HTTPException(404, "no such run")
    return found[0]


@app.get("/v1/quarantine")
def list_quarantine(who: Admin, conn: Db, limit: Limit = 50):
    return rows(conn, "SELECT * FROM quarantine WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
                [who["tenant"], limit])


# --- members ---

def claims_by_member(conn, tenant: str, source: str, ids: list[str]) -> dict[str, list[dict]]:
    """Latest version of each claim. A resubmission shares member, code and service date."""
    found = {}
    for row in rows(conn, """SELECT DISTINCT ON (mbr_id, service_date, code) mbr_id, code, service_date, received_date
                             FROM raw_claim WHERE tenant_id = %s AND source = %s AND mbr_id = ANY(%s)
                             ORDER BY mbr_id, service_date DESC, code, received_date DESC NULLS LAST, payload_hash""",
                    [tenant, source, ids]):
        found.setdefault(row.pop("mbr_id"), []).append(row)
    return found


def member_view(row: dict, claims: list[dict]) -> dict:
    return {
        "mbr_id": row["mbr_id"], "source": row["source"], **row["record"]["fields"],
        "contactable": row["contactable"], "not_contactable_because": row["blocks"] + row["group_blocks"],
        "gaps": worklist.gap_status(row["record"], claims),
    }


@app.get("/v1/members/{mbr_id}")
def get_member(mbr_id: str, who: Caller, conn: Db, source: Source):
    """One golden record with claims and the origin of every field. Each lookup is audited."""
    found = rows(conn, "SELECT * FROM golden_member WHERE tenant_id = %s AND source = %s AND mbr_id = %s",
                 [who["tenant"], source, mbr_id.strip().upper()])
    if not found:
        raise HTTPException(404, "no such member")
    row = found[0]
    ingest.audit(conn, who["tenant"], "member_read", who["actor"], source, row["mbr_id"])
    claims = claims_by_member(conn, who["tenant"], source, [row["mbr_id"]]).get(row["mbr_id"], [])
    return member_view(row, claims) | {
        "claims": claims, "data_issues": row["record"]["data_issues"],
        "provenance": row["record"]["provenance"], "golden_hash": row["golden_hash"],
    }


@app.get("/v1/members/{mbr_id}/audit")
def get_member_audit(mbr_id: str, who: Admin, conn: Db, source: Source, limit: Limit = 50):
    return rows(conn, """SELECT event, actor, detail, at FROM audit_log
                         WHERE tenant_id = %s AND source = %s AND mbr_id = %s ORDER BY id DESC LIMIT %s""",
                [who["tenant"], source, mbr_id.strip().upper(), limit])


@app.get("/v1/members")
def search_members(who: Caller, conn: Db, source: Source, care_manager: str | None = None, gap: str | None = None,
                   risk_tier: int | None = None, contactable: bool | None = None,
                   after: str = "", limit: Limit = 50):
    """Filters combine with AND. For the next page, pass next_after as 'after'."""
    where, args = ["tenant_id = %s", "source = %s", "mbr_id > %s"], [who["tenant"], source, after]
    for clause, value in [("lower(care_manager) = lower(%s)", care_manager), ("%s = ANY(open_gaps)", gap and gap.upper()),
                          ("risk_tier = %s", risk_tier), ("contactable = %s", contactable)]:
        if value is not None:
            where.append(clause)
            args.append(value)
    found = rows(conn, f"SELECT * FROM golden_member WHERE {' AND '.join(where)} ORDER BY mbr_id LIMIT %s",
                 args + [limit + 1])
    page = found[:limit]
    claims = claims_by_member(conn, who["tenant"], source, [r["mbr_id"] for r in page])
    return {"data": [member_view(r, claims.get(r["mbr_id"], [])) for r in page],
            "next_after": page[-1]["mbr_id"] if len(found) > limit else None}


@app.get("/v1/worklist")
def get_worklist(care_manager: str, who: Caller, conn: Db, source: Source, limit: Limit = 20):
    """Members this care manager can call, highest priority first, plus why others are left out."""
    panel = rows(conn, """SELECT * FROM golden_member
                          WHERE tenant_id = %s AND source = %s AND lower(care_manager) = lower(%s)""",
                 [who["tenant"], source, care_manager])
    if not panel:
        raise HTTPException(404, "no members for this care manager")
    excluded, callable_rows = {}, []
    for row in panel:
        why = worklist.exclusions(row)
        for reason in why:
            excluded[reason] = excluded.get(reason, 0) + 1
        if not why:
            callable_rows.append(row)
    callable_rows.sort(key=lambda r: worklist.priority_key(r["record"]["fields"], r["mbr_id"]))
    top = callable_rows[:limit]
    claims = claims_by_member(conn, who["tenant"], source, [r["mbr_id"] for r in top])
    return {
        "care_manager": panel[0]["care_manager"], "priority_rule": worklist.PRIORITY_RULE,
        "panel_size": len(panel), "callable": len(callable_rows), "excluded": excluded,
        "data": [{"rank": i, "reasons": worklist.reasons(r["record"]["fields"])}
                 | member_view(r, claims.get(r["mbr_id"], [])) for i, r in enumerate(top, 1)],
    }


# --- Today's 20 ---
# Kept apart from the current list on purpose: a fault here, or in the cutoffs file, cannot affect it.

def coverage(conn, tenant: str, source: str, care_manager: str | None = None) -> list[dict]:
    """Per care manager: how many members can be called, and why the rest cannot."""
    where, args = "tenant_id = %s AND source = %s", [tenant, source]
    if care_manager is not None:
        where, args = where + " AND lower(care_manager) = lower(%s)", args + [care_manager]
    return rows(conn, f"""
        WITH reasons AS (SELECT care_manager, {worklist.LEFT_OUT} AS why FROM golden_member WHERE {where}),
        totals AS (SELECT lower(care_manager) AS id, min(care_manager) AS care_manager, count(*) AS panel_size,
                          count(*) FILTER (WHERE cardinality(why) = 0) AS callable FROM reasons GROUP BY 1),
        counted AS (SELECT lower(care_manager) AS id, reason, count(*) AS n
                    FROM reasons, unnest(why) AS reason GROUP BY 1, 2)
        SELECT t.care_manager, t.panel_size, t.callable, coalesce((SELECT json_object_agg(reason, n ORDER BY n DESC, reason)
            FROM counted c WHERE c.id IS NOT DISTINCT FROM t.id), '{{}}') AS excluded
        FROM totals t ORDER BY t.care_manager NULLS LAST""", args)


def todays_20(conn, tenant: str, source: str, care_manager: str) -> dict:
    snapshot = conn.execute("""SELECT max(snapshot_date) FROM ingest_run WHERE tenant_id = %s AND source = %s
                               AND kind = 'members' AND status = 'completed'""", [tenant, source]).fetchone()[0]
    found = coverage(conn, tenant, source, care_manager)
    if not found:
        raise HTTPException(404, "no members for this care manager")
    weighting = os.environ.get("DEADLINE_WEIGHTING", "on").lower() != "off"
    try:
        cutoffs = worklist.load_cutoffs()
    except (OSError, KeyError, ValueError, AttributeError):
        logs.event("cutoffs_unreadable", logging.ERROR)
        raise HTTPException(503, "measure cutoffs are unavailable; use /v1/worklist") from None

    scoring = cutoffs if weighting else {}
    top = rows(conn, f"""SELECT * FROM golden_member
                         WHERE tenant_id = %(tenant)s AND source = %(source)s AND lower(care_manager) = lower(%(manager)s)
                         AND cardinality({worklist.LEFT_OUT}) = 0
                         ORDER BY {worklist.TODAY_ORDER} LIMIT 20""",
               {"tenant": tenant, "source": source, "manager": care_manager,
                "urgent": [m for m in scoring if worklist.is_urgent(worklist.days_left(m, scoring, snapshot))]})
    claims = claims_by_member(conn, tenant, source, [r["mbr_id"] for r in top])
    data = []
    for rank, row in enumerate(top, 1):
        fields = row["record"]["fields"]
        base, score = worklist.base_score(fields), worklist.today_score(fields, scoring, snapshot)
        member = member_view(row, claims.get(row["mbr_id"], []))
        urgent = []
        for gap in member["gaps"]:
            days = worklist.days_left(gap["measure"], cutoffs, snapshot)
            gap |= {"closure_cutoff": cutoffs.get(gap["measure"]), "days_left": days}
            if weighting and worklist.is_urgent(days):
                urgent.append(f"{gap['measure']} cutoff in {days} days")
        why = worklist.reasons(fields) + ([f"score doubled: {', '.join(urgent)}"] if urgent else [])
        data.append({"rank": rank, "score": score, "base_score": base, "reasons": why} | member)
    return {"snapshot_date": snapshot, "deadline_weighting": "on" if weighting else "off",
            **found[0], "data": data}


@app.get("/v1/worklist/today")
def get_today(care_manager: str, who: Caller, conn: Db, source: Source):
    """Up to 20 members for one care manager to call today, plus why others are left out.

    A member's score doubles once if any open gap is under 30 days from its cutoff,
    counted from the export snapshot. Consent and duplicate rules match /v1/worklist.
    """
    return todays_20(conn, who["tenant"], source, care_manager)


PAGE_STYLE = """<meta charset="utf-8"><meta name="viewport" content="width=device-width">
<style>body{font:15px system-ui;margin:2rem}table{border-collapse:collapse;margin:1rem 0}
td,th{border:1px solid #ccc;padding:.4rem .7rem;text-align:left;vertical-align:top}small{color:#555}</style>"""


def left_out(excluded: dict) -> str:
    return html.escape(", ".join(f"{count} {reason.replace('_', ' ')}" for reason, count in excluded.items()) or "none")


@app.get("/today", response_class=HTMLResponse)
def today_page(who: Caller, conn: Db, source: Source, care_manager: str = ""):
    """Today's 20 as a page. In a browser, leave the username blank and use the key as password."""
    e = lambda value: html.escape(str(value))
    if not care_manager:
        body = ""
        for c in coverage(conn, who["tenant"], source):
            name = c["care_manager"]
            link = f'<a href="/today?{urlencode({"care_manager": name, "source": source})}">{e(name)}</a>' if name else "No care manager"
            body += (f"<tr><td>{link}</td><td>{c['panel_size']}</td><td>{c['callable']}</td>"
                     f"<td>{left_out(c['excluded'])}</td></tr>")
        return f"""<!doctype html><html lang="en"><title>Today's 20</title>{PAGE_STYLE}
<h1>Today's 20</h1><p>Up to 20 members per care manager. Choose a name to see the list.</p>
<table><tr><th>Care manager</th><th>Members</th><th>Can be called</th><th>Left out (a member can have two reasons)</th></tr>
{body}</table></html>"""

    t = todays_20(conn, who["tenant"], source, care_manager)
    body = "".join(
        f"<tr><td>{m['rank']}</td><td>{e(m['first_name'])} {e(m['last_name'])}<br><small>{e(m['mbr_id'])}</small></td>"
        f"<td>{e(m['phone'])}<br><small>language: {e(m['preferred_language'])}</small></td>"
        f"<td>{'<br>'.join(e(g['measure'] + (' (possibly closed)' if g['status'] != 'open' else '') + (f': {g["days_left"]} days left' if g['days_left'] is not None else '')) for g in m['gaps'])}</td>"
        f"<td>{m['score']}</td><td>{'<br>'.join(map(e, m['reasons']))}</td></tr>" for m in t["data"])
    return f"""<!doctype html><html lang="en"><title>Today's 20: {e(t["care_manager"])}</title>{PAGE_STYLE}
<p><a href="/today">All care managers</a></p><h1>Today's 20: {e(t["care_manager"])}</h1>
<p>Showing {len(t["data"])} of {t["callable"]} members who can be called, from {t["panel_size"]} in total.
Left out: {left_out(t["excluded"])}.</p>
<p>Days are counted from the {t["snapshot_date"]} export. Deadline weighting is {t["deadline_weighting"]}.</p>
<table><tr><th>Rank</th><th>Member</th><th>Phone</th><th>Open gaps</th><th>Score</th><th>Why</th></tr>
{body}</table></html>"""


# --- suspected duplicates ---

@app.get("/v1/review-queue")
def review_queue(who: Admin, conn: Db):
    """Members sharing a name and birth year under different IDs."""
    return rows(conn, """SELECT match_key AS review_id, array_agg(source || ':' || mbr_id ORDER BY source, mbr_id) AS members,
                                array_agg(contactable ORDER BY source, mbr_id) AS contactable
                         FROM golden_member g WHERE tenant_id = %s AND match_key IS NOT NULL
                         GROUP BY match_key HAVING count(*) > 1 AND NOT EXISTS (
                             SELECT 1 FROM distinct_decision d WHERE d.tenant_id = %s AND d.match_key = g.match_key
                             AND d.members = array_agg(g.source || ':' || g.mbr_id ORDER BY g.source, g.mbr_id))
                         ORDER BY match_key""", [who["tenant"], who["tenant"]])


class Distinct(BaseModel):
    members: list[str]


@app.post("/v1/review-queue/{review_id}/confirm-distinct")
def confirm_distinct(review_id: str, body: Distinct, who: Admin, conn: Db):
    """Record that these members are different people, which releases the hold."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [who["tenant"]])
    current = [r["ref"] for r in rows(conn, """SELECT source || ':' || mbr_id AS ref FROM golden_member
                                               WHERE tenant_id = %s AND match_key = %s""", [who["tenant"], review_id])]
    if len(current) < 2 or sorted(current) != sorted(body.members):
        raise HTTPException(409, "members do not match the current review item")
    conn.execute("""INSERT INTO distinct_decision VALUES (%s, %s, %s)
                    ON CONFLICT (tenant_id, match_key) DO UPDATE SET members = excluded.members""",
                 [who["tenant"], review_id, sorted(current)])
    ingest.refresh_groups(conn, who["tenant"], [review_id])
    for ref in current:
        ingest.audit(conn, who["tenant"], "confirmed_distinct", who["actor"], *ref.split(":", 1), {"review_id": review_id})
    return {"review_id": review_id, "members": sorted(current), "status": "distinct"}


# --- status ---

@app.get("/v1/status")
def status(who: Admin, conn: Db):
    tenant = who["tenant"]
    claims, dead = conn.execute("""SELECT (SELECT count(*) FROM raw_claim WHERE tenant_id = %s),
                                          (SELECT count(*) FROM quarantine WHERE tenant_id = %s)""",
                                [tenant, tenant]).fetchone()
    return {"tenant": tenant, "members": ingest.summary(conn, tenant), "claims": claims, "quarantined": dead,
            "safety": ingest.safety(conn, tenant), "fingerprint": ingest.fingerprint(conn, tenant),
            "runs": list_runs(who, conn, 20)}


@app.get("/admin", response_class=HTMLResponse)
def admin_page(who: Admin, conn: Db):
    """The same status as a page. In a browser, leave the username blank and use the key as password."""
    s = status(who, conn)

    def table(head, body):
        cells = lambda tag, row: "".join(f"<{tag}>{html.escape(str(c))}</{tag}>" for c in row)
        return (f"<table><tr>{cells('th', head)}</tr>" + "".join(f"<tr>{cells('td', r)}</tr>" for r in body) + "</table>")

    m = s["members"]
    counts = [("Golden members", m["total"]), ("Contactable", m["contactable"]), ("Claims", s["claims"]),
              ("Quarantined records", s["quarantined"]), *((f"Blocked: {k}", v) for k, v in m["blocked"].items()),
              *((f"Data issue: {k}", v) for k, v in m["data_issues"].items())]
    columns = ["started_at", "kind", "page", "status", "received", "accepted", "unchanged", "quarantined", "id"]
    safe = not any(s["safety"].values())
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><title>Ingest status</title>
<style>body{{font:15px system-ui;margin:2rem;max-width:70rem}}table{{border-collapse:collapse;margin:1rem 0}}
td,th{{border:1px solid #ccc;padding:.35rem .7rem;text-align:left}}.bad{{color:#b00020}}</style>
<h1>Ingest status: {html.escape(s["tenant"])}</h1>
<h2>Safety checks: <span class="{'' if safe else 'bad'}">{'pass' if safe else 'FAIL'}</span></h2>
{table(["Check (must be 0)", "Count"], s["safety"].items())}
<h2>Counts</h2>{table(["", "Count"], counts)}
<p>Fingerprint of all golden records: <code>{s["fingerprint"]}</code><br>A replay must not change it.</p>
<h2>Recent runs</h2>{table(columns, [[r[c] for c in columns] for r in s["runs"]])}</html>"""
