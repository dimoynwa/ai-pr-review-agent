-- Database schema, applied idempotently on every API and worker start (FR-25).
-- Every statement must be safe to run again. There is no migration tool in v1:
-- a new column is added with ADD COLUMN IF NOT EXISTS; any other changed table
-- definition needs a fresh volume (or, for code_chunks, `ingest --rebuild`).
-- {{EMBEDDING_DIMENSIONS}} is replaced with the configured vector size (FR-23).

CREATE EXTENSION IF NOT EXISTS timescaledb;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS vectorscale CASCADE;

-- Retrieval corpus for the later RAG phase (dormant, DECISION-e2c20be7).
-- file_hash lets ingest skip unchanged files.
CREATE TABLE IF NOT EXISTS code_chunks (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project     text        NOT NULL,
    file_path   text        NOT NULL,
    start_line  integer     NOT NULL,
    end_line    integer     NOT NULL,
    file_hash   text        NOT NULL,
    content     text        NOT NULL,
    embedding   vector({{EMBEDDING_DIMENSIONS}}) NOT NULL,
    -- 'simple' configuration: identifiers are not stemmed (FR-17).
    tsv         tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project, file_path, start_line)
);
CREATE INDEX IF NOT EXISTS code_chunks_embedding_idx ON code_chunks USING diskann (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS code_chunks_tsv_idx ON code_chunks USING gin (tsv);

-- Proof, cost and audit trail (FR-20). review_id is NULL for ingestion events.
-- No foreign key: events are dropped by the retention policy, not by review deletes.
CREATE TABLE IF NOT EXISTS agent_events (
    ts          timestamptz NOT NULL DEFAULT now(),
    review_id   bigint,
    project     text        NOT NULL,
    agent       text,
    event_type  text        NOT NULL,
    model       text,
    tokens_in   integer,
    tokens_out  integer,
    cost_usd    numeric(12, 6) NOT NULL DEFAULT 0,
    latency_ms  integer,
    outcome     text,
    detail      jsonb
);
-- One-day chunks so the 7-day retention (FR-27) drops data close to its age.
SELECT create_hypertable('agent_events', by_range('ts', INTERVAL '1 day'), if_not_exists => TRUE);
SELECT add_retention_policy('agent_events', INTERVAL '7 days', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS agent_events_review_idx ON agent_events (review_id, ts);

-- One review per MR head (FR-5): the unique key is the idempotency guarantee.
CREATE TABLE IF NOT EXISTS reviews (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id          bigint      NOT NULL,
    project_path        text        NOT NULL,
    mr_iid              bigint      NOT NULL,
    head_sha            text        NOT NULL,
    diff_refs           jsonb,
    state               text        NOT NULL DEFAULT 'queued',  -- reviews_state_check below
    partial             boolean     NOT NULL DEFAULT false,
    failed_agents       text[]      NOT NULL DEFAULT '{}',
    overall_confidence  real,
    summary_note_id     bigint,
    error               text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    started_at          timestamptz,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id, mr_iid, head_sha)
);
-- The state check is (re)created when it lacks 'closed' (FR-15, added after v1), so
-- databases created before it get the wider check too.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'reviews_state_check'
                   AND pg_get_constraintdef(oid) LIKE '%closed%') THEN
        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_state_check;
        ALTER TABLE reviews ADD CONSTRAINT reviews_state_check CHECK (state IN (
            'queued', 'running', 'pending_approval', 'approved', 'published',
            'publish_failed', 'rejected', 'superseded', 'skipped_too_large',
            'budget_exceeded', 'failed', 'closed'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS reviews_state_idx ON reviews (state);
CREATE INDEX IF NOT EXISTS reviews_created_at_idx ON reviews (created_at);
-- The review context the specialists received (FR-34); added after v1, hence ALTER.
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS context jsonb;

-- Grode graph of one commit, gzip-compressed (FR-35). A graph built by another
-- Grode version (locked commit + GRAPH_SCHEMA_VERSION) is a cache miss and is
-- replaced. Rows older than 7 days are deleted by the worker's daily cleanup (FR-27).
CREATE TABLE IF NOT EXISTS code_graphs (
    project_id         bigint      NOT NULL,
    sha                text        NOT NULL,
    grode_version      text        NOT NULL,
    graph              bytea       NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, sha)
);
CREATE INDEX IF NOT EXISTS code_graphs_created_at_idx ON code_graphs (created_at);
-- The commit's archive (tar.gz), the snapshot method source is read from (FR-34);
-- added after T-31, hence ALTER. A row without it is a cache miss.
ALTER TABLE code_graphs ADD COLUMN IF NOT EXISTS archive bytea;
-- T-31 created the column as codeatlas_version; Grode replaced codeatlas (T-34).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = 'code_graphs'
                 AND column_name = 'codeatlas_version') THEN
        ALTER TABLE code_graphs RENAME COLUMN codeatlas_version TO grode_version;
    END IF;
END $$;

-- Findings (glossary). agent_type and agreed_agents are set by code, never by the model (FR-10).
CREATE TABLE IF NOT EXISTS findings (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_id       bigint  NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    agent_type      text    NOT NULL CHECK (agent_type IN ('security', 'quality', 'tests', 'docs')),
    severity        text    NOT NULL CHECK (severity IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO')),
    category        text    NOT NULL CHECK (category IN (
                        'injection', 'secrets', 'auth', 'crypto', 'unsafe-deserialization',
                        'input-validation', 'data-exposure', 'vulnerable-dependency',
                        'logic-error', 'error-handling', 'concurrency', 'resource-leak',
                        'performance', 'complexity', 'missing-test', 'weak-test',
                        'missing-doc', 'outdated-doc', 'other')),
    summary         text    NOT NULL,
    file_path       text    NOT NULL,
    line_start      integer NOT NULL,
    line_end        integer NOT NULL CHECK (line_end >= line_start),
    suggestion      text    NOT NULL DEFAULT '',
    confidence      real    NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    rationale       text    NOT NULL,
    agreed_agents   text[]  NOT NULL DEFAULT '{}',
    fingerprint     text,
    published_at    timestamptz
);
CREATE INDEX IF NOT EXISTS findings_review_idx ON findings (review_id);

-- Human decisions (FR-15). Deleted only with their review by the 7-day cleanup (FR-27).
CREATE TABLE IF NOT EXISTS hitl_decisions (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_id    bigint      NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    username     text        NOT NULL,
    decision     text        NOT NULL,  -- hitl_decisions_decision_check below
    reason       text,
    finding_ids  bigint[],   -- approved subset; NULL means all findings
    decided_at   timestamptz NOT NULL DEFAULT now()
);

-- 'close' came after v1: (re)created when missing, as reviews_state_check above.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'hitl_decisions_decision_check'
                   AND pg_get_constraintdef(oid) LIKE '%close%') THEN
        ALTER TABLE hitl_decisions DROP CONSTRAINT IF EXISTS hitl_decisions_decision_check;
        ALTER TABLE hitl_decisions ADD CONSTRAINT hitl_decisions_decision_check
            CHECK (decision IN ('approve', 'reject', 'close'));
    END IF;
END $$;

-- Audit integrity (NFR-7): events and decisions are never updated.
CREATE OR REPLACE FUNCTION forbid_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is insert-only (NFR-7)', TG_TABLE_NAME;
END;
$$;
CREATE OR REPLACE TRIGGER agent_events_insert_only BEFORE UPDATE ON agent_events
    FOR EACH ROW EXECUTE FUNCTION forbid_update();
CREATE OR REPLACE TRIGGER hitl_decisions_insert_only BEFORE UPDATE ON hitl_decisions
    FOR EACH ROW EXECUTE FUNCTION forbid_update();
