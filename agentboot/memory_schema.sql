-- agentboot.memory schema (ADR-0001). Idempotent: safe to apply repeatedly.
-- Every table is prefixed mem_ so it can sit beside the live palantir_* tables during migration.
-- Requires the extensions `vector` (pgvector) and `pg_trgm` (created by a superuser beforehand).

CREATE TABLE IF NOT EXISTS mem_meta (
    key   text PRIMARY KEY,
    value text NOT NULL
);

-- One row per file, session or manual note that memories come from.
CREATE TABLE IF NOT EXISTS mem_source (
    id          bigserial PRIMARY KEY,
    kind        text NOT NULL CHECK (kind IN ('doc', 'session', 'manual')),
    uri         text NOT NULL,
    src_hash    text,
    plane       text NOT NULL DEFAULT 'lab',
    owner       text,
    ingested_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (kind, uri)
);

-- The SEMANTIC leaf: a piece of text with its embedding and its full-text vector.
CREATE TABLE IF NOT EXISTS mem_chunk (
    id           bigserial PRIMARY KEY,
    source_id    bigint NOT NULL REFERENCES mem_source(id),
    ix           integer NOT NULL,
    content      text NOT NULL,
    content_hash text NOT NULL,
    embedding    vector(768) NOT NULL,
    tsv          tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, ix),
    UNIQUE (source_id, content_hash)
);

-- Breadcrumbs: [[db:<session_id>#<seg_ix>]] resolves here, keyed, no model in the path.
CREATE TABLE IF NOT EXISTS mem_crumb (
    chunk_id   bigint PRIMARY KEY REFERENCES mem_chunk(id),
    session_id text NOT NULL,
    seg_ix     integer NOT NULL,
    summary    text,
    UNIQUE (session_id, seg_ix)
);

-- Facts: bi-temporal, never deleted. valid_at/invalid_at = true in the world; created_at/expired_at = believed by us.
CREATE TABLE IF NOT EXISTS mem_fact (
    id            bigserial PRIMARY KEY,
    text          text NOT NULL,
    content_hash  text NOT NULL,
    embedding     vector(768) NOT NULL,
    tsv           tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    agent         text,
    session_id    text,
    plane         text NOT NULL DEFAULT 'lab',
    owner         text,
    status        text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'active', 'rejected')),
    confidence    real,
    valid_at      timestamptz,
    invalid_at    timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    expired_at    timestamptz,
    superseded_by bigint REFERENCES mem_fact(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS mem_fact_dedup ON mem_fact (plane, coalesce(owner, ''), content_hash);

-- The JOIN, as provenance: which chunks a fact came from. assert_fact refuses a fact without rows here.
CREATE TABLE IF NOT EXISTS mem_fact_source (
    fact_id  bigint NOT NULL REFERENCES mem_fact(id),
    chunk_id bigint NOT NULL REFERENCES mem_chunk(id),
    PRIMARY KEY (fact_id, chunk_id)
);

-- Entities (resolver is a later stage): a table and mention links, no graph database.
CREATE TABLE IF NOT EXISTS mem_entity (
    id        bigserial PRIMARY KEY,
    name      text NOT NULL,
    norm_name text NOT NULL,
    kind      text NOT NULL DEFAULT 'thing',
    UNIQUE (norm_name, kind)
);
CREATE TABLE IF NOT EXISTS mem_fact_entity (
    fact_id   bigint NOT NULL REFERENCES mem_fact(id),
    entity_id bigint NOT NULL REFERENCES mem_entity(id),
    PRIMARY KEY (fact_id, entity_id)
);

-- Append-only audit of every change to chunks and facts. Written by trigger; UPDATE/DELETE on it are refused.
CREATE TABLE IF NOT EXISTS mem_history (
    id         bigserial PRIMARY KEY,
    table_name text NOT NULL,
    row_id     bigint NOT NULL,
    op         text NOT NULL,
    old        jsonb,
    new        jsonb,
    actor      text,
    reason     text,
    at         timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS mem_chunk_embedding ON mem_chunk USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS mem_fact_embedding  ON mem_fact  USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS mem_chunk_tsv ON mem_chunk USING gin (tsv);
CREATE INDEX IF NOT EXISTS mem_fact_tsv  ON mem_fact  USING gin (tsv);
CREATE INDEX IF NOT EXISTS mem_fact_current ON mem_fact (plane) WHERE expired_at IS NULL;
CREATE INDEX IF NOT EXISTS mem_history_row ON mem_history (table_name, row_id);

-- History writer. The embedding is left out of old/new (768 floats per row would bloat the audit, and it is
-- reproducible from the text). actor/reason come from per-transaction settings set by the library.
CREATE OR REPLACE FUNCTION mem_record_history() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO mem_history (table_name, row_id, op, old, new, actor, reason)
    VALUES (
        TG_TABLE_NAME,
        coalesce(NEW.id, OLD.id),
        TG_OP,
        CASE WHEN TG_OP IN ('UPDATE', 'DELETE') THEN to_jsonb(OLD) - 'embedding' - 'tsv' END,
        CASE WHEN TG_OP IN ('INSERT', 'UPDATE') THEN to_jsonb(NEW) - 'embedding' - 'tsv' END,
        nullif(current_setting('agentboot.actor', true), ''),
        nullif(current_setting('agentboot.reason', true), '')
    );
    RETURN coalesce(NEW, OLD);
END $$;

CREATE OR REPLACE FUNCTION mem_history_is_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'mem_history is append-only (ADR-0001): % refused', TG_OP;
END $$;

DROP TRIGGER IF EXISTS mem_chunk_history ON mem_chunk;
CREATE TRIGGER mem_chunk_history AFTER INSERT OR UPDATE OR DELETE ON mem_chunk
    FOR EACH ROW EXECUTE FUNCTION mem_record_history();
DROP TRIGGER IF EXISTS mem_fact_history ON mem_fact;
CREATE TRIGGER mem_fact_history AFTER INSERT OR UPDATE OR DELETE ON mem_fact
    FOR EACH ROW EXECUTE FUNCTION mem_record_history();
DROP TRIGGER IF EXISTS mem_history_append_only ON mem_history;
CREATE TRIGGER mem_history_append_only BEFORE UPDATE OR DELETE ON mem_history
    FOR EACH ROW EXECUTE FUNCTION mem_history_is_append_only();

INSERT INTO mem_meta (key, value) VALUES ('schema_version', '1'), ('embed_dim', '768')
    ON CONFLICT (key) DO NOTHING;

-- ── schema v2 (additive, idempotent - safe on live tables) ─────────────────────────────────────────────────
-- A changed file RETIRES its old chunks instead of deleting them (never delete; recall(as_of) still sees them).
-- Uniqueness of (source, content) and (source, ix) only holds among CURRENT chunks.
ALTER TABLE mem_chunk ADD COLUMN IF NOT EXISTS retired_at timestamptz;
ALTER TABLE mem_chunk DROP CONSTRAINT IF EXISTS mem_chunk_source_id_ix_key;
ALTER TABLE mem_chunk DROP CONSTRAINT IF EXISTS mem_chunk_source_id_content_hash_key;
CREATE UNIQUE INDEX IF NOT EXISTS mem_chunk_current_content ON mem_chunk (source_id, content_hash) WHERE retired_at IS NULL;
CREATE INDEX IF NOT EXISTS mem_chunk_source ON mem_chunk (source_id) WHERE retired_at IS NULL;
UPDATE mem_meta SET value = '2' WHERE key = 'schema_version' AND value = '1';
