"""agentboot.memory against a REAL Postgres + pgvector (ADR-0001).

Runs only when AGENTBOOT_TEST_PG_DSN points at a throwaway database that already has the `vector` and `pg_trgm`
extensions; otherwise every test skips. Never point it at a database holding real memories: each test truncates
the mem_* tables.
"""
import hashlib
import math
import os
import re
from datetime import datetime, timedelta, timezone

import pytest

DSN = os.environ.get("AGENTBOOT_TEST_PG_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTBOOT_TEST_PG_DSN not set (needs a throwaway Postgres)")

from agentboot.local_embedding import EmbedRefused  # noqa: E402
from agentboot.memory import MemoryStore, content_hash  # noqa: E402


def fake_embed(texts):
    """Deterministic bag-of-words embedding: texts sharing words land near each other. No model needed."""
    out = []
    for text in texts:
        v = [0.0] * 768
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 768] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        out.append([x / n for x in v])
    return out


@pytest.fixture
def store():
    s = MemoryStore(dsn=DSN, embed=fake_embed, embed_endpoint="http://127.0.0.1:11434/v1/embeddings")
    s.apply_schema()
    with s._tx("test reset") as cur:
        cur.execute("truncate mem_fact_entity, mem_entity, mem_fact_source, mem_fact, mem_crumb, mem_chunk, "
                    "mem_source, mem_history restart identity cascade")
    yield s
    s.close()


def test_schema_apply_is_idempotent(store):
    store.apply_schema()
    store.apply_schema()
    assert store.status()["chunks"] == 0


def test_remember_lands_once_and_dedups(store):
    r1 = store.remember("Erebor is the Postgres primary for every database")
    assert r1 and r1.landed["postgres"] == "ok" and "chunk" in r1.refs
    r2 = store.remember("Erebor  is the Postgres primary for every   database")   # same after normalising
    assert r2 and r2.landed["postgres"] == "dedup" and r2.refs["chunk"] == r1.refs["chunk"]
    assert store.status()["chunks"] == 1


def test_failed_embed_writes_nothing(store):
    def broken(_texts):
        raise ConnectionError("embedder down")
    store.embed = broken
    r = store.remember("this must not land")
    assert not r and "embed" in r.required_failed and "postgres" not in r.landed
    assert store.status()["chunks"] == 0


def test_remote_embedder_refused_before_any_write(store):
    store.embed_endpoint = "https://api.example.com/v1/embeddings"
    with pytest.raises(EmbedRefused):
        store.remember("private text that must never leave the machine")
    assert store.status()["chunks"] == 0


def test_recall_ranks_the_relevant_chunk_first(store):
    store.remember("the minas mirror holds the pgbackrest repository for erebor", kind="doc", uri="doc:backups")
    store.remember("lauren uses the family group in authentik", kind="doc", uri="doc:identity")
    hits = store.recall("where is the pgbackrest repository")
    assert hits and "pgbackrest" in hits[0]["text"]


def test_breadcrumb_expands_by_key(store):
    r = store.remember("session segment about the vlan 10 move", session_id="d16b2788", seg_ix=3,
                       summary="IoT moved to VLAN 10")
    assert r.refs["crumb"] == "db:d16b2788#3"
    got = store.expand("[[db:d16b2788#3]]")
    assert got["summary"] == "IoT moved to VLAN 10" and "vlan 10" in got["text"]
    assert store.expand("[[db:d16b2788#99]]") is None


def test_fact_needs_sources_and_starts_proposed(store):
    with pytest.raises(ValueError):
        store.assert_fact("erebor runs postgres 16", [])
    chunk = int(store.remember("erebor runs native postgres 16.11").refs["chunk"])
    r = store.assert_fact("erebor runs postgres 16", [chunk])
    fid = int(r.refs["fact"])
    assert store.expand(f"fact:{fid}")["status"] == "proposed"
    assert not any(h["type"] == "fact" for h in store.recall("erebor postgres"))       # proposed is not recalled
    store.promote(fid)
    assert any(h["type"] == "fact" and h["id"] == fid for h in store.recall("erebor postgres"))
    assert store.expand(f"fact:{fid}")["sources"] == [chunk]


def test_invalidate_never_deletes_and_as_of_remembers(store):
    chunk = int(store.remember("the home wan ip was 50.29.244.90").refs["chunk"])
    fid = int(store.assert_fact("home wan ip is 50.29.244.90", [chunk]).refs["fact"])
    store.promote(fid)
    before = datetime.now(timezone.utc)
    store.invalidate(fid, "ISP changed the IP to 75.97.167.145")
    assert not any(h["type"] == "fact" and h["id"] == fid for h in store.recall("home wan ip"))
    then = store.recall("home wan ip", as_of=before - timedelta(microseconds=1) + timedelta(microseconds=1))
    assert any(h["type"] == "fact" and h["id"] == fid for h in then)                   # believed back then
    fact = store.expand(f"fact:{fid}")
    assert fact["expired_at"] is not None and fact["text"] == "home wan ip is 50.29.244.90"
    ops = [h["op"] for h in store.history("mem_fact", fid)]
    assert ops == ["INSERT", "UPDATE", "UPDATE"]                                       # insert, promote, invalidate
    assert store.history("mem_fact", fid)[-1]["reason"].startswith("ISP changed")
    with pytest.raises(ValueError):
        store.invalidate(fid, "twice")


def test_history_is_append_only(store):
    store.remember("anything at all")
    with pytest.raises(Exception, match="append-only"):
        with store._tx("tamper") as cur:
            cur.execute("delete from mem_history")


def test_content_hash_normalises_whitespace():
    assert content_hash("a  b\nc") == content_hash("a b c")


def _mini_palantir(store, model="nomic-embed-text"):
    """Build a miniature live Red Book (palantir_*) in the test database."""
    with store._tx("test palantir") as cur:
        cur.execute("drop table if exists palantir_docs, palantir_sessions, palantir_meta")
        cur.execute("create table palantir_meta (schema_version int, embed_model text, embed_dim int, "
                    "created timestamptz not null default now())")
        cur.execute("insert into palantir_meta values (1, %s, 768)", (model,))
        cur.execute("create table palantir_docs (id bigserial primary key, path text, chunk_ix int, content text, "
                    "embedding vector(768), updated timestamptz not null default now(), src_hash text, "
                    "unique (path, chunk_ix))")
        cur.execute("create table palantir_sessions (id bigserial primary key, session_id text, seg_ix int, "
                    "ts timestamptz not null default now(), breadcrumb text, content text, embedding vector(768), "
                    "unique (session_id, seg_ix))")
        docs = [("vault/erebor.md", 0, "\n  Erebor  holds\tthe DB tier\n"), ("vault/erebor.md", 1, "backups go to minas"),
                ("vault/dns.md", 0, "ns1 is barad-dur")]
        for path, ix, text in docs:
            cur.execute("insert into palantir_docs (path, chunk_ix, content, embedding, src_hash) "
                        "values (%s, %s, %s, %s::vector, 'h')", (path, ix, text, _v(text)))
        for sid, ix, summ, text in [("s1", 0, "vlan 10 move", "moved iot to vlan 10"),
                                    ("s1", 1, "cam renumber", "cameras to vlan 4")]:
            cur.execute("insert into palantir_sessions (session_id, seg_ix, breadcrumb, content, embedding) "
                        "values (%s, %s, %s, %s, %s::vector)", (sid, ix, f"[[db:{sid}#{ix}]] {summ}", text, _v(text)))


def _v(text):
    from agentboot.memory import _vec
    return _vec(fake_embed([text])[0])


def test_migrate_from_palantir_is_complete_idempotent_and_hash_consistent(store):
    _mini_palantir(store)
    got = store.migrate_from_palantir()
    assert got == {"docs_copied": 3, "sessions_copied": 2, "crumbs": 2, "palantir_docs": 3, "palantir_sessions": 2}
    again = store.migrate_from_palantir()
    assert again["docs_copied"] == again["sessions_copied"] == again["crumbs"] == 0       # idempotent
    assert store.expand("[[db:s1#1]]")["summary"] == "cam renumber"
    # the SQL hash matches Python's: remembering the same text into the same source dedups
    r = store.remember("Erebor holds the DB tier", kind="doc", uri="vault/erebor.md")
    assert r.landed["postgres"] == "dedup"
    assert store.recall("backups go to minas")[0]["text"] == "backups go to minas"      # copied vectors work


def test_migrate_refuses_a_different_embedding_space(store):
    from agentboot.memory import MemoryUnavailable
    _mini_palantir(store, model="some-other-model")
    with pytest.raises(MemoryUnavailable, match="embedding space mismatch"):
        store.migrate_from_palantir()
    assert store.status()["chunks"] == 0


def test_sync_source_keeps_adds_retires_and_never_deletes(store):
    r1 = store.sync_source("doc", "vault/a.md", ["alpha para", "beta para", "gamma para"], src_hash="h1")
    assert r1 and r1.refs["added"] == "3" and r1.refs["retired"] == "0"
    before = datetime.now(timezone.utc)
    r2 = store.sync_source("doc", "vault/a.md", ["alpha para", "beta para", "delta para"], src_hash="h2")
    assert r2 and (r2.refs["kept"], r2.refs["added"], r2.refs["retired"]) == ("2", "1", "1")
    texts_now = [h["text"] for h in store.recall("gamma para", k=10)]
    assert "gamma para" not in texts_now and "delta para" in [h["text"] for h in store.recall("delta para", k=10)]
    texts_then = [h["text"] for h in store.recall("gamma para", k=10, as_of=before)]
    assert "gamma para" in texts_then                                                   # the file as it was
    with store._tx("t") as cur:
        cur.execute("select id from mem_chunk where content = 'gamma para'")
        gid = cur.fetchone()[0]
    assert [h["op"] for h in store.history("mem_chunk", gid)] == ["INSERT", "UPDATE"]  # retired, not deleted
    r3 = store.sync_source("doc", "vault/a.md", ["alpha para", "beta para", "delta para"], src_hash="h2")
    assert (r3.refs["added"], r3.refs["retired"]) == ("0", "0")                         # idempotent


def test_sync_source_failed_embed_writes_nothing(store):
    def broken(_t):
        raise ConnectionError("down")
    store.embed = broken
    r = store.sync_source("doc", "vault/b.md", ["one", "two"])
    assert not r and "embed" in r.required_failed
    assert store.status()["sources"] == 0 and store.status()["chunks"] == 0


def test_caller_vectors_used_and_checked(store):
    vecs = fake_embed(["x para", "y para"])
    r = store.sync_source("doc", "vault/c.md", ["x para", "y para"], vectors=vecs)
    assert r and r.refs["added"] == "2"
    with pytest.raises(ValueError):
        store.sync_source("doc", "vault/c.md", ["x para"], vectors=vecs)                 # count mismatch
    bad = store.sync_source("doc", "vault/d.md", ["z para"], vectors=[[0.1] * 10])
    assert not bad                                                                        # wrong dimension refused
    r2 = store.remember("session seg", session_id="s9", seg_ix=0, vector=fake_embed(["session seg"])[0])
    assert r2 and r2.landed["embed"] == "caller"
