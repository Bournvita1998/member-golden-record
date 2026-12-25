CREATE TABLE IF NOT EXISTS ingest_run (
    id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    source text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('members', 'claims')),
    status text NOT NULL CHECK (status IN ('completed', 'failed')),
    snapshot_date date,
    page int,
    total_pages int,
    received int NOT NULL DEFAULT 0,
    accepted int NOT NULL DEFAULT 0,
    unchanged int NOT NULL DEFAULT 0,
    quarantined int NOT NULL DEFAULT 0,
    report jsonb NOT NULL DEFAULT '{}',
    error text,
    started_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL DEFAULT now(),
    CHECK (status = 'failed' OR received = accepted + unchanged + quarantined)
);
CREATE INDEX IF NOT EXISTS ingest_run_recent ON ingest_run (tenant_id, started_at DESC);

-- Every distinct version of every member record. Golden records rebuild from here.
CREATE TABLE IF NOT EXISTS raw_member (
    tenant_id text NOT NULL,
    source text NOT NULL,
    mbr_id text NOT NULL,
    payload_hash text NOT NULL,
    payload jsonb NOT NULL,
    snapshot_date date NOT NULL,
    first_run_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, source, mbr_id, payload_hash)
);

CREATE TABLE IF NOT EXISTS raw_claim (
    tenant_id text NOT NULL,
    source text NOT NULL,
    mbr_id text NOT NULL,
    payload_hash text NOT NULL,
    code text NOT NULL,
    service_date date NOT NULL,
    received_date date,
    payload jsonb NOT NULL,
    first_run_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, source, mbr_id, payload_hash)
);

-- Dead letters. Payload is text because a bad record may not be valid jsonb.
CREATE TABLE IF NOT EXISTS quarantine (
    tenant_id text NOT NULL,
    source text NOT NULL,
    kind text NOT NULL,
    payload_hash text NOT NULL,
    reason text NOT NULL,
    payload text NOT NULL,
    first_run_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, source, kind, payload_hash)
);

CREATE TABLE IF NOT EXISTS golden_member (
    tenant_id text NOT NULL,
    source text NOT NULL,
    mbr_id text NOT NULL,
    record jsonb NOT NULL,
    golden_hash text NOT NULL,
    care_manager text,
    risk_tier int,
    open_gaps text[] NOT NULL,
    last_contact_at timestamptz,
    opt_out text NOT NULL,
    deceased boolean NOT NULL,
    match_key text,
    blocks text[] NOT NULL,        -- from this member's own records
    group_blocks text[] NOT NULL,  -- from suspected duplicates
    contactable boolean NOT NULL
        GENERATED ALWAYS AS (cardinality(blocks) = 0 AND cardinality(group_blocks) = 0) STORED,
    PRIMARY KEY (tenant_id, source, mbr_id),
    -- Last line of defence: the database refuses a contactable opted-out or deceased member.
    CONSTRAINT never_contact_blocked CHECK (
        cardinality(blocks) > 0 OR (opt_out = 'not_opted_out' AND NOT deceased)
    )
);
CREATE INDEX IF NOT EXISTS golden_care_manager ON golden_member (tenant_id, lower(care_manager));
CREATE INDEX IF NOT EXISTS golden_match_key ON golden_member (tenant_id, match_key);

-- A reviewer's decision that exactly these members are different people.
CREATE TABLE IF NOT EXISTS distinct_decision (
    tenant_id text NOT NULL,
    match_key text NOT NULL,
    members text[] NOT NULL,
    PRIMARY KEY (tenant_id, match_key)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id text NOT NULL,
    event text NOT NULL,           -- merge, member_read, confirmed_distinct
    source text,
    mbr_id text,
    actor text NOT NULL,           -- run ID or API key fingerprint
    detail jsonb NOT NULL DEFAULT '{}',
    at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_member ON audit_log (tenant_id, mbr_id, id);
