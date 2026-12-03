-- ============================================================================
-- 001_schema.sql — local CRM sandbox + hygiene warehouse (DuckDB dialect)
--
-- The crm_* tables mirror the shape of a HubSpot / Salesforce org so the
-- engine runs the same way against the sandbox and a live CRM. Everything
-- the agent writes is recorded in crm_audit_log first.
-- ============================================================================

CREATE TABLE IF NOT EXISTS crm_accounts (
    account_id      VARCHAR PRIMARY KEY,
    name            VARCHAR,
    domain          VARCHAR,
    industry        VARCHAR,
    employee_count  INTEGER,
    country         VARCHAR,
    merged_into     VARCHAR,            -- soft-merge pointer (never hard-delete)
    is_deleted      BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMP,
    updated_at      TIMESTAMP
);

CREATE TABLE IF NOT EXISTS crm_contacts (
    contact_id        VARCHAR PRIMARY KEY,
    first_name        VARCHAR,
    last_name         VARCHAR,
    email             VARCHAR,
    phone             VARCHAR,
    title             VARCHAR,
    persona           VARCHAR,          -- engineering | sales | marketing | revops | ...
    seniority         VARCHAR,          -- c_level | vp | director | manager | ic
    account_id        VARCHAR,
    state             VARCHAR,
    country           VARCHAR,
    lead_status       VARCHAR,          -- new | contacted | interested | meeting_requested | nurture | ooo | referred | unsubscribed
    lifecycle_stage   VARCHAR,
    do_not_contact    BOOLEAN DEFAULT FALSE,
    referred_by       VARCHAR,          -- contact_id that referred this contact
    source            VARCHAR,
    last_activity_at  TIMESTAMP,
    merged_into       VARCHAR,
    is_deleted        BOOLEAN DEFAULT FALSE,
    created_at        TIMESTAMP,
    updated_at        TIMESTAMP
);

CREATE TABLE IF NOT EXISTS crm_tasks (
    task_id      VARCHAR PRIMARY KEY,
    contact_id   VARCHAR,
    subject      VARCHAR,
    body         VARCHAR,
    due_date     DATE,
    status       VARCHAR,               -- open | done | cancelled
    created_by   VARCHAR,
    is_deleted   BOOLEAN DEFAULT FALSE,
    created_at   TIMESTAMP,
    updated_at   TIMESTAMP
);

-- ---------------------------------------------------------------------------
-- Reversible audit log. One row per field-level change, in apply order (seq).
-- `old_value` / `new_value` are JSON so NULLs and types round-trip exactly.
-- `before_snapshot` is the full record before the first change in the run.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS crm_audit_log (
    change_id        VARCHAR PRIMARY KEY,
    run_id           VARCHAR NOT NULL,
    seq              INTEGER NOT NULL,
    object_type      VARCHAR NOT NULL,  -- contact | account | task
    object_id        VARCHAR NOT NULL,
    action           VARCHAR NOT NULL,  -- update | create
    field            VARCHAR,
    old_value        JSON,
    new_value        JSON,
    before_snapshot  JSON,
    reason           VARCHAR,           -- e.g. dedupe:merge, normalize:email, reply:ooo
    rolled_back_at   TIMESTAMP,
    rollback_run_id  VARCHAR,
    created_at       TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_runs (
    run_id       VARCHAR PRIMARY KEY,
    kind         VARCHAR NOT NULL,      -- nightly | reply | rollback
    status       VARCHAR NOT NULL,      -- running | succeeded | failed | rolled_back
    dry_run      BOOLEAN DEFAULT FALSE,
    provider     VARCHAR,
    started_at   TIMESTAMP NOT NULL,
    finished_at  TIMESTAMP,
    stats        JSON,
    error        VARCHAR
);

-- Gray-zone duplicate pairs that neither rules nor the model were sure about.
CREATE TABLE IF NOT EXISTS merge_review_queue (
    run_id        VARCHAR,
    contact_a     VARCHAR,
    contact_b     VARCHAR,
    fuzzy_score   DOUBLE,
    model_prob    DOUBLE,
    reason        VARCHAR,
    created_at    TIMESTAMP
);

-- Every inbound reply and what the agent decided.
CREATE TABLE IF NOT EXISTS reply_events (
    event_id          VARCHAR PRIMARY KEY,
    run_id            VARCHAR,
    source            VARCHAR,          -- smartlead | instantly | gmail | generic
    from_email        VARCHAR,
    contact_id        VARCHAR,
    received_at       TIMESTAMP,
    subject           VARCHAR,
    body              VARCHAR,
    bucket            VARCHAR,
    confidence        DOUBLE,
    probabilities     JSON,
    return_date       DATE,
    referral_email    VARCHAR,
    referral_name     VARCHAR,
    actions           JSON,
    needs_human       BOOLEAN,
    classifier        VARCHAR,          -- drex | rules
    latency_ms        DOUBLE,
    created_at        TIMESTAMP
);
