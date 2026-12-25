import json
import os
from pathlib import Path

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "postgresql://localhost/granite_test")
os.environ["API_KEYS"] = ",".join([
    "test-admin-key-0001:granite-peak:admin", "test-reader-key-001:granite-peak:reader",
    "other-admin-key-001:other-plan:admin"])

import pytest
from fastapi.testclient import TestClient

from app.main import app

DATA = Path(__file__).parent.parent / "data"
ADMIN = {"X-API-Key": "test-admin-key-0001"}
READER = {"X-API-Key": "test-reader-key-001"}
OTHER = {"X-API-Key": "other-admin-key-001"}


@pytest.fixture(scope="session")
def server():
    with TestClient(app) as client:
        yield client


@pytest.fixture
def client(server):
    with app.state.pool.connection() as conn:
        conn.execute("""TRUNCATE ingest_run, raw_member, raw_claim, quarantine, golden_member,
                        distinct_decision, audit_log""")
    return server


def load(name):
    return json.loads((DATA / f"{name}.json").read_text())


PAGES = [load(f"members_page_{i}") for i in (1, 2, 3)]
CLAIMS = load("recent_claims")


def send(client, doc, kind="members", headers=ADMIN):
    return client.post("/v1/ingest-runs", params={"kind": kind}, json=doc, headers=headers)


def page(*records, snapshot="2026-12-16"):
    return {"snapshot_date": snapshot, "page": 1, "total_pages": 1, "data": list(records)}


def status(client, headers=ADMIN):
    return client.get("/v1/status", headers=headers).json()
