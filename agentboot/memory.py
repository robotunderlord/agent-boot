"""agentboot.memory - the memory layer, ours and smaller: one Postgres, never deletes, honest about every write.

ADR-0001 (docs/adr/0001-memory-layer-postgres.md). The TripleEmbedder's contract, kept and tightened:

* The JOIN is still a first-class role - provenance rows (`mem_fact_source`, `mem_crumb`) - but it lives in the same
  database as the leaves, so a memory's rows commit in ONE transaction. A half-written memory cannot exist.
* What still happens outside that transaction (the embedding call) is reported through the same `WriteResult`, and
  a failed embed writes NOTHING.
* Embeddings are computed locally or not at all (the same refusal as `semantic.py`).
* Facts are never deleted. A contradiction invalidates (bi-temporal columns); `recall(as_of=...)` answers what was
  believed then. Every change lands in an append-only history written by a database trigger.
* Facts need provenance: `assert_fact` refuses a fact that cites no source chunks.

Optional extra: `pip install 'agent-boot[postgres]'` (psycopg 3). The import is deferred so the core package keeps
working with the standard library alone.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .local_embedding import EmbedRefused, WriteResult

SCHEMA_SQL = Path(__file__).with_name("memory_schema.sql")
INSTALL_HINT = "uv pip install 'agent-boot[postgres]'"
EMBED_DIM = 768
RRF_K = 60                  # the Red Book's rank fusion constant
CANDIDATES = 30             # per retrieval arm
RECENCY_HALF_LIFE_DAYS = 30.0
CRUMB_RE = re.compile(r"^\[?\[?db:(?P<sid>[^#\]]+)#(?P<ix>\d+)\]?\]?$")


class MemoryUnavailable(Exception):
    """Raised when the store cannot be used: no driver, no database, or an unsafe configuration."""


def _psycopg():
    """Import psycopg on demand, or raise with the command that installs it."""
    try:
        import psycopg  # noqa: PLC0415 - deliberately deferred: optional extra
    except ImportError as exc:
        raise MemoryUnavailable(f"psycopg is not installed - {INSTALL_HINT}") from exc
    return psycopg


def content_hash(text: str) -> str:
    """Return the dedup key for a text: sha256 of its whitespace-normalised form."""
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def _vec(values: Sequence[float]) -> str:
    """Return pgvector's text form for a vector."""
    return "[" + ",".join(f"{float(v):.7g}" for v in values) + "]"


@dataclass
class MemoryStore:
    """The memory layer over one Postgres database.

    `embed` is injected: a callable taking a list of texts and returning one vector per text. It must be served
    locally; pass `embed_endpoint` (its URL) and anything but this machine is refused before a single write.
    """

    dsn: str
    embed: Callable[[list[str]], list[list[float]]]
    embed_endpoint: str = ""
    actor: str = "gandalf"
    dim: int = EMBED_DIM
    _conn: Any = field(default=None, repr=False)

    # ── safety + connection ─────────────────────────────────────────────────────────────────────
    def _refuse_remote(self) -> None:
        """Raise EmbedRefused if embedding would happen anywhere but this machine."""
        if not self.embed_endpoint:
            return
        from .semantic import SemanticStore, SemanticUnavailable  # noqa: PLC0415
        try:
            SemanticStore(embed_endpoint=self.embed_endpoint)._refuse_remote_embedder()
        except SemanticUnavailable as exc:
            raise EmbedRefused(str(exc)) from exc

    def connect(self) -> MemoryStore:
        """Open the connection (idempotent). Raises MemoryUnavailable."""
        if self._conn is None or self._conn.closed:
            psycopg = _psycopg()
            try:
                self._conn = psycopg.connect(self.dsn, autocommit=False)
            except Exception as exc:  # noqa: BLE001
                raise MemoryUnavailable(f"cannot connect: {type(exc).__name__}: {exc}") from exc
        return self

    def close(self) -> None:
        """Close the connection if open."""
        if self._conn is not None and not self._conn.closed:
            self._conn.close()

    def _tx(self, reason: str = ""):
        """Return a transaction context with actor/reason set for the history trigger."""
        self.connect()
        conn = self._conn

        class _Tx:
            def __enter__(self_inner):
                self_inner.cur = conn.cursor()
                self_inner.cur.execute("select set_config('agentboot.actor', %s, true), "
                                       "set_config('agentboot.reason', %s, true)", (self.actor, reason))
                return self_inner.cur

            def __exit__(self_inner, exc_type, exc, tb):
                if exc_type is None:
                    conn.commit()
                else:
                    conn.rollback()
                self_inner.cur.close()
                return False
        return _Tx()

    def apply_schema(self) -> None:
        """Create or update the mem_* tables, indexes and triggers. Idempotent."""
        with self._tx("apply schema") as cur:
            cur.execute(SCHEMA_SQL.read_text())

    def _embed_one(self, text: str) -> list[float]:
        vectors = self.embed([text])
        if not vectors or len(vectors[0]) != self.dim:
            got = len(vectors[0]) if vectors else 0
            raise MemoryUnavailable(f"embedder returned {got} dims, expected {self.dim}")
        return vectors[0]

    def _checked(self, vector: Sequence[float]) -> list[float]:
        """Accept a caller-computed vector only at this store's dimension (same space is the caller's promise)."""
        if len(vector) != self.dim:
            raise MemoryUnavailable(f"caller vector has {len(vector)} dims, expected {self.dim}")
        return list(vector)

    def sync_source(self, kind: str, uri: str, chunks: Sequence[str], *, src_hash: str | None = None,
                    plane: str = "lab", owner: str | None = None,
                    vectors: Sequence[Sequence[float]] | None = None) -> WriteResult:
        """Make a file's CURRENT chunks exactly `chunks`, in one transaction - never deleting.

        Unchanged chunks (same content hash) are kept; new ones are inserted; current chunks no longer present are
        RETIRED (retired_at), so recall(as_of=earlier) still sees the file as it was. `vectors`, if given, must be the
        caller's embeddings of `chunks` in this store's space; otherwise only the NEW chunks are embedded here.
        """
        chunks = [c for c in chunks if c.strip()]
        if vectors is not None and len(vectors) != len(chunks):
            raise ValueError("vectors must match chunks one to one")
        self._refuse_remote()
        result = WriteResult()
        hashes = [content_hash(c) for c in chunks]
        try:
            with self._tx(f"sync {kind} {uri}") as cur:
                cur.execute("""insert into mem_source (kind, uri, src_hash, plane, owner) values (%s, %s, %s, %s, %s)
                               on conflict (kind, uri) do update set src_hash = excluded.src_hash, ingested_at = now()
                               returning id""", (kind, uri, src_hash, plane, owner))
                source_id = cur.fetchone()[0]
                cur.execute("select id, content_hash from mem_chunk where source_id = %s and retired_at is null",
                            (source_id,))
                current = {h: cid for cid, h in cur.fetchall()}
                new_ix = [i for i, h in enumerate(hashes) if h not in current]
                if new_ix:
                    try:
                        if vectors is not None:
                            new_vecs = [self._checked(vectors[i]) for i in new_ix]
                        else:
                            new_vecs = self.embed([chunks[i] for i in new_ix])
                            if len(new_vecs) != len(new_ix) or any(len(v) != self.dim for v in new_vecs):
                                raise MemoryUnavailable("embedder returned the wrong number or size of vectors")
                        result.landed["embed"] = "ok"
                    except Exception as exc:  # noqa: BLE001 - nothing will be written: the tx rolls back
                        result.failed["embed"] = f"{type(exc).__name__}: {exc}"
                        result.required_failed.add("embed")
                        raise
                    cur.execute("select coalesce(max(ix) + 1, 0) from mem_chunk where source_id = %s", (source_id,))
                    next_ix = cur.fetchone()[0]
                    for n, (i, vec) in enumerate(zip(new_ix, new_vecs)):
                        cur.execute("""insert into mem_chunk (source_id, ix, content, content_hash, embedding)
                                       values (%s, %s, %s, %s, %s::vector)""",
                                    (source_id, next_ix + n, chunks[i], hashes[i], _vec(vec)))
                gone = [cid for h, cid in current.items() if h not in set(hashes)]
                if gone:
                    cur.execute("update mem_chunk set retired_at = now() where id = any(%s)", (gone,))
            result.landed["postgres"] = "ok"
            result.refs.update({"source": str(source_id), "added": str(len(new_ix)), "kept": str(len(chunks) - len(new_ix)),
                                "retired": str(len(gone))})
        except Exception as exc:  # noqa: BLE001
            if "embed" not in result.failed:
                result.failed["postgres"] = f"{type(exc).__name__}: {exc}"
                result.required_failed.add("postgres")
        return result

    # ── write ───────────────────────────────────────────────────────────────────────────────────
    def remember(self, text: str, *, kind: str = "manual", uri: str | None = None, session_id: str | None = None,
                 seg_ix: int | None = None, plane: str = "lab", owner: str | None = None,
                 summary: str | None = None, vector: Sequence[float] | None = None) -> WriteResult:
        """Store a piece of text (a doc chunk, a session segment, a note). One transaction; dedups by content.

        A session segment (`session_id` + `seg_ix`) also gets its breadcrumb, `[[db:<session_id>#<seg_ix>]]`.
        Returns a WriteResult whose refs name the source and chunk ids; falsy if anything required failed.
        """
        if not text.strip():
            raise ValueError("refusing to remember an empty string - it will never be recalled")
        if (session_id is None) != (seg_ix is None):
            raise ValueError("session_id and seg_ix go together (they ARE the breadcrumb)")
        self._refuse_remote()
        result = WriteResult()
        h = content_hash(text)
        if uri is None:
            uri = f"session:{session_id}" if session_id else f"manual:{h[:16]}"
        if session_id:
            kind = "session"

        try:                                    # OUTSIDE the transaction: the only step that can half-happen.
            supplied = vector is not None
            vector = self._checked(vector) if supplied else self._embed_one(text)
            result.landed["embed"] = "caller" if supplied else "ok"
        except Exception as exc:  # noqa: BLE001 - reported, and nothing is written
            result.failed["embed"] = f"{type(exc).__name__}: {exc}"
            result.required_failed.add("embed")
            return result

        try:
            with self._tx(f"remember {kind}") as cur:
                cur.execute("""insert into mem_source (kind, uri, plane, owner) values (%s, %s, %s, %s)
                               on conflict (kind, uri) do update set kind = excluded.kind returning id""",
                            (kind, uri, plane, owner))
                source_id = cur.fetchone()[0]
                cur.execute("select id from mem_chunk where source_id = %s and content_hash = %s and retired_at is null",
                            (source_id, h))
                row = cur.fetchone()
                if row:
                    chunk_id, deduped = row[0], True
                else:
                    cur.execute("select coalesce(max(ix) + 1, 0) from mem_chunk where source_id = %s", (source_id,))
                    ix = cur.fetchone()[0]
                    cur.execute("""insert into mem_chunk (source_id, ix, content, content_hash, embedding)
                                   values (%s, %s, %s, %s, %s::vector) returning id""",
                                (source_id, ix, text, h, _vec(vector)))
                    chunk_id, deduped = cur.fetchone()[0], False
                if session_id is not None:
                    cur.execute("""insert into mem_crumb (chunk_id, session_id, seg_ix, summary)
                                   values (%s, %s, %s, %s) on conflict (session_id, seg_ix) do nothing""",
                                (chunk_id, session_id, seg_ix, summary))
            result.landed["postgres"] = "dedup" if deduped else "ok"
            result.refs.update({"source": str(source_id), "chunk": str(chunk_id)})
            if session_id is not None:
                result.refs["crumb"] = f"db:{session_id}#{seg_ix}"
        except Exception as exc:  # noqa: BLE001 - the transaction rolled back: nothing landed
            result.failed["postgres"] = f"{type(exc).__name__}: {exc}"
            result.required_failed.add("postgres")
        return result

    def assert_fact(self, text: str, source_chunk_ids: Sequence[int], *, valid_at: datetime | None = None,
                    plane: str = "lab", owner: str | None = None, agent: str | None = None,
                    session_id: str | None = None, confidence: float | None = None) -> WriteResult:
        """Add a fact as PROPOSED, citing the chunks it came from. Refused without sources (the join rule)."""
        if not text.strip():
            raise ValueError("refusing an empty fact")
        if not source_chunk_ids:
            raise ValueError("refusing a fact with no sources - provenance is the join (ADR-0001)")
        self._refuse_remote()
        result = WriteResult()
        try:
            vector = self._embed_one(text)
            result.landed["embed"] = "ok"
        except Exception as exc:  # noqa: BLE001
            result.failed["embed"] = f"{type(exc).__name__}: {exc}"
            result.required_failed.add("embed")
            return result
        h = content_hash(text)
        try:
            with self._tx("assert fact") as cur:
                cur.execute("""select id from mem_fact where plane = %s and coalesce(owner, '') = coalesce(%s, '')
                               and content_hash = %s""", (plane, owner, h))
                row = cur.fetchone()
                if row:
                    fact_id, deduped = row[0], True
                else:
                    cur.execute("""insert into mem_fact (text, content_hash, embedding, agent, session_id, plane, owner,
                                                         confidence, valid_at)
                                   values (%s, %s, %s::vector, %s, %s, %s, %s, %s, %s) returning id""",
                                (text, h, _vec(vector), agent, session_id, plane, owner, confidence, valid_at))
                    fact_id, deduped = cur.fetchone()[0], False
                for cid in source_chunk_ids:
                    cur.execute("insert into mem_fact_source (fact_id, chunk_id) values (%s, %s) on conflict do nothing",
                                (fact_id, int(cid)))
            result.landed["postgres"] = "dedup" if deduped else "ok"
            result.refs["fact"] = str(fact_id)
        except Exception as exc:  # noqa: BLE001
            result.failed["postgres"] = f"{type(exc).__name__}: {exc}"
            result.required_failed.add("postgres")
        return result

    def promote(self, fact_id: int, reason: str = "promoted") -> None:
        """Make a proposed fact active (recalled by default)."""
        with self._tx(reason) as cur:
            cur.execute("update mem_fact set status = 'active' where id = %s and status = 'proposed'", (fact_id,))
            if cur.rowcount != 1:
                raise ValueError(f"fact {fact_id} is not a proposed fact")

    def invalidate(self, fact_id: int, reason: str, *, invalid_at: datetime | None = None,
                   superseded_by: int | None = None) -> None:
        """Stop believing a fact - NEVER delete it. It stays answerable through recall(as_of=earlier)."""
        if not reason.strip():
            raise ValueError("an invalidation needs a reason (it is kept in the history)")
        with self._tx(reason) as cur:
            cur.execute("""update mem_fact set expired_at = now(), invalid_at = coalesce(%s, now()),
                                               superseded_by = %s
                           where id = %s and expired_at is null""", (invalid_at, superseded_by, fact_id))
            if cur.rowcount != 1:
                raise ValueError(f"fact {fact_id} does not exist or is already invalidated")

    def migrate_from_palantir(self, *, expect_model: str = "nomic-embed-text") -> dict:
        """Copy the live Red Book (palantir_docs + palantir_sessions, same database) into mem_* in ONE transaction.

        Additive and idempotent: palantir_* is only READ and stays the rollback; rows already migrated are skipped.
        The vectors are copied as-is, which is only valid in the SAME embedding space - so palantir_meta must name
        `expect_model` at this store's dimension, or the migration refuses before touching anything.
        """
        with self._tx("migrate from palantir") as cur:
            cur.execute("select embed_model, embed_dim from palantir_meta order by created desc limit 1")
            row = cur.fetchone()
            if row is None or row[0] != expect_model or int(row[1]) != self.dim:
                raise MemoryUnavailable(f"embedding space mismatch: palantir_meta={row}, expected "
                                        f"{expect_model}/{self.dim} - copying vectors would be wrong; re-embed instead")
            cur.execute("""insert into mem_source (kind, uri, src_hash, plane)
                           select 'doc', path, max(src_hash), 'lab' from palantir_docs group by path
                           on conflict (kind, uri) do nothing""")
            cur.execute("""insert into mem_chunk (source_id, ix, content, content_hash, embedding, created_at)
                           select s.id, d.chunk_ix, d.content, encode(sha256(convert_to(
                                      btrim(regexp_replace(d.content, '\\s+', ' ', 'g')), 'UTF8')), 'hex'),
                                  d.embedding, d.updated
                           from palantir_docs d join mem_source s on s.kind = 'doc' and s.uri = d.path
                           where d.embedding is not null
                           on conflict do nothing""")
            docs = cur.rowcount
            cur.execute("""insert into mem_source (kind, uri, plane)
                           select distinct 'session', 'session:' || session_id, 'lab' from palantir_sessions
                           on conflict (kind, uri) do nothing""")
            cur.execute("""insert into mem_chunk (source_id, ix, content, content_hash, embedding, created_at)
                           select s.id, p.seg_ix, p.content, encode(sha256(convert_to(
                                      btrim(regexp_replace(p.content, '\\s+', ' ', 'g')), 'UTF8')), 'hex'),
                                  p.embedding, p.ts
                           from palantir_sessions p
                           join mem_source s on s.kind = 'session' and s.uri = 'session:' || p.session_id
                           where p.embedding is not null
                           on conflict do nothing""")
            sessions = cur.rowcount
            cur.execute("""insert into mem_crumb (chunk_id, session_id, seg_ix, summary)
                           select c.id, p.session_id, p.seg_ix,
                                  nullif(btrim(regexp_replace(p.breadcrumb, '^\\[\\[db:[^]]*\\]\\]\\s*', '')), '')
                           from palantir_sessions p
                           join mem_source s on s.kind = 'session' and s.uri = 'session:' || p.session_id
                           join mem_chunk c on c.source_id = s.id and c.ix = p.seg_ix
                           on conflict do nothing""")
            crumbs = cur.rowcount
            cur.execute("""select (select count(*) from palantir_docs where embedding is not null),
                                  (select count(*) from palantir_sessions where embedding is not null)""")
            src_docs, src_sessions = cur.fetchone()
        return {"docs_copied": docs, "sessions_copied": sessions, "crumbs": crumbs,
                "palantir_docs": src_docs, "palantir_sessions": src_sessions}

    # ── read ────────────────────────────────────────────────────────────────────────────────────
    def recall(self, query: str, *, k: int = 8, plane: str | None = None, session_id: str | None = None,
               as_of: datetime | None = None, include_proposed: bool = False,
               kinds: Sequence[str] = ("chunk", "fact")) -> list[dict]:
        """Hybrid recall: rank fusion (RRF) of vector and full-text arms over chunks and facts.

        Facts are filtered to what was believed at `as_of` (default: now). Session chunks and facts get a gentle
        recency weight; documents never do.
        """
        if not query.strip():
            return []
        self._refuse_remote()
        qvec = _vec(self._embed_one(query))
        at = as_of or datetime.now(timezone.utc)
        scores: dict[tuple[str, int], float] = {}
        rows: dict[tuple[str, int], dict] = {}
        self.connect()
        with self._conn.cursor() as cur:
            arms = []
            if "chunk" in kinds:
                where = "s.plane = coalesce(%(plane)s, s.plane) and (%(sid)s::text is null or c.source_id in " \
                        "(select id from mem_source where uri = 'session:' || %(sid)s)) " \
                        "and c.created_at <= %(at)s and (c.retired_at is null or c.retired_at > %(at)s)"
                base = ("select 'chunk', c.id, c.content, s.kind, c.created_at, s.uri from mem_chunk c "
                        f"join mem_source s on s.id = c.source_id where {where}")
                arms.append(base + " order by c.embedding <=> %(q)s::vector limit %(n)s")
                arms.append(base + " and c.tsv @@ plainto_tsquery('english', %(text)s) "
                                   "order by ts_rank(c.tsv, plainto_tsquery('english', %(text)s)) desc limit %(n)s")
            if "fact" in kinds:
                status = "('active','proposed')" if include_proposed else "('active')"
                where = (f"f.status in {status} and f.plane = coalesce(%(plane)s, f.plane) "
                         "and f.created_at <= %(at)s and (f.expired_at is null or f.expired_at > %(at)s) "
                         "and (f.invalid_at is null or f.invalid_at > %(at)s)")
                base = f"select 'fact', f.id, f.text, 'fact', f.created_at, null from mem_fact f where {where}"
                arms.append(base + " order by f.embedding <=> %(q)s::vector limit %(n)s")
                arms.append(base + " and f.tsv @@ plainto_tsquery('english', %(text)s) "
                                   "order by ts_rank(f.tsv, plainto_tsquery('english', %(text)s)) desc limit %(n)s")
            params = {"plane": plane, "sid": session_id, "q": qvec, "text": query, "n": CANDIDATES, "at": at}
            for sql in arms:
                cur.execute(sql, params)
                for rank, (typ, rid, text, kind, created, uri) in enumerate(cur.fetchall()):
                    key = (typ, rid)
                    scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank + 1)
                    rows[key] = {"type": typ, "id": rid, "text": text, "kind": kind,
                                 "created_at": created, "uri": uri}
        now = datetime.now(timezone.utc)
        for key, row in rows.items():
            if row["kind"] in ("session", "fact"):
                age_days = max(0.0, (now - row["created_at"]).total_seconds() / 86400)
                decay = math.pow(0.5, age_days / RECENCY_HALF_LIFE_DAYS)
                scores[key] *= 0.75 + 0.25 * decay          # recency nudges, never dominates
        ranked = sorted(scores, key=scores.get, reverse=True)[:k]
        return [{**rows[key], "score": round(scores[key], 6)} for key in ranked]

    def expand(self, ref: str) -> dict | None:
        """Resolve an exact reference - `[[db:sid#ix]]`, `chunk:N` or `fact:N` - by key. No model in the path."""
        ref = ref.strip()
        self.connect()
        with self._conn.cursor() as cur:
            m = CRUMB_RE.match(ref)
            if m:
                cur.execute("""select c.id, c.content, k.summary, s.uri from mem_crumb k
                               join mem_chunk c on c.id = k.chunk_id join mem_source s on s.id = c.source_id
                               where k.session_id = %s and k.seg_ix = %s""", (m["sid"], int(m["ix"])))
                r = cur.fetchone()
                return None if r is None else {"type": "crumb", "chunk_id": r[0], "text": r[1],
                                               "summary": r[2], "uri": r[3]}
            typ, _, num = ref.partition(":")
            if not num.isdigit():
                raise ValueError(f"unknown reference {ref!r} (use [[db:sid#ix]], chunk:N or fact:N)")
            if typ == "chunk":
                cur.execute("""select c.id, c.content, s.kind, s.uri, c.created_at from mem_chunk c
                               join mem_source s on s.id = c.source_id where c.id = %s""", (int(num),))
                r = cur.fetchone()
                return None if r is None else {"type": "chunk", "id": r[0], "text": r[1], "kind": r[2],
                                               "uri": r[3], "created_at": r[4]}
            if typ == "fact":
                cur.execute("""select id, text, status, valid_at, invalid_at, created_at, expired_at, superseded_by
                               from mem_fact where id = %s""", (int(num),))
                r = cur.fetchone()
                if r is None:
                    return None
                cur.execute("select chunk_id from mem_fact_source where fact_id = %s order by chunk_id", (int(num),))
                sources = [x[0] for x in cur.fetchall()]
                keys = ("id", "text", "status", "valid_at", "invalid_at", "created_at", "expired_at", "superseded_by")
                return {"type": "fact", **dict(zip(keys, r)), "sources": sources}
            raise ValueError(f"unknown reference type {typ!r}")

    def history(self, table: str, row_id: int) -> list[dict]:
        """The audit trail of one chunk or fact, oldest first."""
        if table not in ("mem_chunk", "mem_fact"):
            raise ValueError("history is kept for mem_chunk and mem_fact")
        self.connect()
        with self._conn.cursor() as cur:
            cur.execute("""select op, old, new, actor, reason, at from mem_history
                           where table_name = %s and row_id = %s order by id""", (table, row_id))
            keys = ("op", "old", "new", "actor", "reason", "at")
            return [dict(zip(keys, r)) for r in cur.fetchall()]

    def status(self) -> dict:
        """Counts and freshness, for the boot line and the status tool."""
        self.connect()
        with self._conn.cursor() as cur:
            cur.execute("""select (select count(*) from mem_source), (select count(*) from mem_chunk),
                                  (select count(*) from mem_crumb), (select max(created_at) from mem_chunk),
                                  (select count(*) from mem_history)""")
            sources, chunks, crumbs, last, hist = cur.fetchone()
            cur.execute("""select status, count(*) filter (where expired_at is null), count(*) filter
                           (where expired_at is not null) from mem_fact group by status""")
            facts = {s: {"current": cur_n, "invalidated": inv} for s, cur_n, inv in cur.fetchall()}
        return {"sources": sources, "chunks": chunks, "crumbs": crumbs, "last_chunk_at": last,
                "history_rows": hist, "facts": facts}
