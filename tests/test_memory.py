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
