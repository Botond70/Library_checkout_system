"""Keeping DERIVED copies in sync with the source of truth (lab 10: lineage, outbox, relay).

Source of truth for a catalogue record = MongoDB. Each record has a `version` (raised by catalogue.update_book)
and, while its derived copies still need work, `refresh_pending: true` (the outbox, set in the same write).

Derived copies, each recording the catalogue version it was built from (`source_version`):
  pgvector  book_embeddings.source_version (+ the full-text tsvector `fts`, + books.title / books.genre,
            all in the same transaction)
  Qdrant    payload.source_version
  Neo4j     Book.source_version (and the WRITTEN_BY edge)
  Redis     cached decisions carry catalogue_version (or none at all)

A copy is STALE when its source_version is lower than the record's version (lab 10: parent_version < version).
Versions replace the old timestamp check, which compared only the pgvector copy and so missed every other copy.
"""
import json
from datetime import datetime, timezone

from pgvector.psycopg import register_vector
from qdrant_client import models as qm

from . import config
from .db import mongo, neo, pg, qdrant, rds
from .decision import invalidate_book
from .embed import embed
from .hybrid import FTS_EXPR, fts_fields

COPIES = ("pgvector", "qdrant", "neo4j", "redis")


def _qdrant_id(book_id):
    return int(book_id[1:]) - 1          # B0001 -> point 0 (same numbering as load_all.py)


# ---------- staleness, per copy, by version ---------------------------------------------------
def stale_copies():
    """{book_id: [stale copy names]} for every book whose derived copies lag behind its catalogue version."""
    source = {d["_id"]: d["version"] for d in mongo().books.find({}, {"version": 1})}
    copy_versions = {}
    with pg() as conn:
        copy_versions["pgvector"] = dict(conn.execute("SELECT book_id, source_version FROM book_embeddings").fetchall())
    pts, offset = [], None
    while True:
        batch, offset = qdrant().scroll(config.QDRANT_COLLECTION, limit=500, offset=offset, with_payload=True,
                                        with_vectors=False)
        pts += batch
        if offset is None:
            break
    copy_versions["qdrant"] = {p.payload["book_id"]: p.payload.get("source_version", 0) for p in pts}
    with neo().session() as s:
        copy_versions["neo4j"] = {r["id"]: r["v"] for r in
                                  s.run("MATCH (b:Book) RETURN b.book_id AS id, coalesce(b.source_version, 0) AS v")}
    out = {}
    for book_id, v in source.items():
        stale = [c for c in ("pgvector", "qdrant", "neo4j") if copy_versions[c].get(book_id, 0) < v]
        out[book_id] = stale
    # Redis: a cached decision that read an older catalogue version
    r = rds()
    for k in r.scan_iter("loan:*:decision"):
        book_id = k.split(":")[3]
        cached = r.get(k)
        if cached and book_id in source:
            cv = json.loads(cached).get("catalogue_version")
            if cv is not None and cv < source[book_id] and "redis" not in out[book_id]:
                out[book_id].append("redis")
    return {b: c for b, c in out.items() if c}


def find_stale():
    """Book ids with at least one stale derived copy."""
    return sorted(stale_copies())


def pending():
    """The outbox: catalogue records whose change has not been fully propagated yet."""
    return sorted(d["_id"] for d in mongo().books.find({"refresh_pending": True}, {"_id": 1}))


# ---------- refresh one book (every step idempotent) -----------------------------------------
def refresh_book(book_id, crash_after=None):
    """Rebuild every derived copy of one book from its current catalogue record.
    Each step writes the source version it used, so a step that ran is visible and a re-run is harmless.
    crash_after: name of a copy after which to raise (only for the failure experiment).
    The outbox marker is cleared only if the record still has the version that was read -- a change that
    arrived during the refresh keeps it pending (lab 10: processed only up to the version just read)."""
    doc = mongo().books.find_one({"_id": book_id})
    v, now = doc["version"], datetime.now(timezone.utc)

    def step_done(name):
        if crash_after == name:
            raise ConnectionError(f"simulated crash after the {name} copy")

    vec = embed([doc["description"]])[0]
    with pg() as conn:
        register_vector(conn)
        conn.execute("UPDATE book_embeddings SET embedding=%s, genre=%s, source_version=%s, refreshed_at=%s, "
                     f"fts = {FTS_EXPR} WHERE book_id=%s", (vec, doc["genre"], v, now, *fts_fields(doc), book_id))
        conn.execute("UPDATE books SET title=%s, genre=%s WHERE book_id=%s", (doc["title"], doc["genre"], book_id))
    step_done("pgvector")
    qdrant().upsert(config.QDRANT_COLLECTION, points=[qm.PointStruct(
        id=_qdrant_id(book_id), vector=vec.tolist(),
        payload={"book_id": book_id, "genre": doc["genre"], "refreshed_at": now.isoformat(), "source_version": v})])
    step_done("qdrant")
    with neo().session() as s:
        s.run("""MATCH (b:Book {book_id:$id}) OPTIONAL MATCH (b)-[old:WRITTEN_BY]->() DELETE old
                 WITH DISTINCT b MERGE (a:Author {name:$author}) MERGE (b)-[:WRITTEN_BY]->(a)
                 SET b.title=$title, b.refreshed_at=$now, b.source_version=$v""",
              id=book_id, author=doc["author"], title=doc["title"], now=now.isoformat(), v=v)
    step_done("neo4j")
    deleted = invalidate_book(book_id)
    mongo().books.update_one({"_id": book_id, "version": v}, {"$unset": {"refresh_pending": ""}})
    return deleted


def relay():
    """Process the outbox: refresh every pending record. A failure leaves that record pending for the next run."""
    done, failed = [], {}
    for book_id in pending():
        try:
            refresh_book(book_id)
            done.append(book_id)
        except Exception as e:                       # keep going; the record stays pending
            failed[book_id] = f"{type(e).__name__}: {e}"
    return {"refreshed": done, "failed": failed}
