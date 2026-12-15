# ADR-0001: The memory layer - ours, smaller, all in Postgres

**Status:** accepted (Eric, 2026-12-15) · **Ticket:** Vikunja #1622 · **Decider:** Eric

## Context

The TripleEmbedder (`agentboot/local_embedding.py`, 2026-08-13) set the contract: one act of remembering, several
homes (a SEMANTIC vector leaf, a LOG leaf, and a LINK store that is the JOIN, written last with the leaves' ids), a
refusal of any remote embedder, and a per-destination `WriteResult` that is truthy only when every required home
accepted. It was never wired to anything live. The Red Book (`redbook` repo: pgvector on Erebor, hybrid FTS+vector
RRF, groomed sessions, `[[db:sid#ix]]` breadcrumbs) is the live memory.

We evaluated adopting an open-source layer instead (#1622). Only Mem0 OSS fitted partly; every other candidate failed a
hard rule (no Postgres backend, paid production graph, retired server, Docker-only, stale). Mem0 itself lacked a
self-hosted MCP server, swallowed partial writes, phoned home by default, and its LLM-on-write update/delete is
exactly the failure we must not have on a 4B local model. Eric: **"finish ours smaller, steal anything we might add
to ours."**

## Decision

1. **One engine, Postgres + pgvector.** Erebor is the primary (Eric's DB-layer model); consumer hosts read native local
   replicas (logical replication). The JOIN stays a first-class role - the provenance tables - but it lives in the same
   database, so a memory's leaf rows and its join rows commit in **one transaction**. The TripleEmbedder's honest
   reporting becomes an atomic guarantee; `WriteResult` is kept for what still happens outside the transaction (the
   embedding call) and for reporting.
2. **Never delete a memory.** Facts carry bi-temporal validity (Graphiti): `valid_at`/`invalid_at` (true in the world)
   and `created_at`/`expired_at` (believed by us). A contradiction INVALIDATES; `superseded_by` points forward.
   `recall(as_of=T)` answers "what did we believe at T".
3. **Every change is audited** in an append-only `mem_history`, written by a trigger so no code path can skip it, and
   protected by a trigger that refuses UPDATE/DELETE on it (Mem0's history, made unskippable).
4. **Facts need provenance.** `assert_fact` is refused without source chunks (the join rule, applied to facts). Facts
   land as `proposed`; promotion to `active` is explicit. No LLM ever updates or deletes (Mem0 removed that in v3).
5. **Dedup is deterministic**: content hashes with unique constraints (extends the Red Book's `src_hash`).
6. **Retrieval**: the Red Book's rank-based RRF over vector + full-text, a stored generated `tsvector`, a validity
   filter on facts, and a gentle recency weight for session chunks and facts only (never documents).
7. **Scope keys are columns** (`plane`, `owner`, `agent`, `session_id`), not free metadata, so planes can be enforced.
8. **Local-only embeddings, unchanged**: the same refusal of any non-local embedder.
9. **No hard delete tool.** Purges are an admin action, and the history keeps the record.

Tables are prefixed `mem_` so the layer sits beside the live `palantir_*` tables in `gandalf_memory` during
migration; the old tables stay as the rollback for one release.

## Stolen, with evidence (research 2026-12-15, #1622)

Bi-temporal invalidation (Graphiti; core of the Zep paper); append-only history (Mem0, kept through v3); ADD-only,
provenance-linked facts (Mem0 v3 removed LLM update/delete after it deleted correct memories); hash dedup (Mem0);
entity table with deterministic resolution first (Graphiti dedup, pg_trgm instead of MinHash) - schema now, resolver
later; generated tsvector + GIN; scope keys as columns (Mem0 v3). **Not stolen:** LLM update/delete, an external graph
database, Graphiti's multi-call extraction (swamps a 3060), Mem0's score fusion (we keep RRF), vendor benchmarks
(disputed; we build our own eval), telemetry, silent side-write failures.

## Consequences

- `agentboot.memory` is an optional extra (`pip install 'agent-boot[postgres]'`); the core stays standard-library.
- The Mongo LINK store (`records.py`) and the can's `state.py` keyed-tier scaffold are superseded; the can's Mongo
  container can be retired.
- Later stages, each its own reviewed change: MCP tools on the gandalf MCP server; migrating `palantir_*` into `mem_*`
  (re-embedding through the same local model); the nightly propose-only consolidation job; the entity resolver; a
  50-question in-house recall eval; the minas logical replica.
