"""Hybrid search in PostgreSQL: full-text (tsvector) + vector (pgvector), fused with RRF (lab 8, lecture 6/11).

The full-text index is another DERIVED copy of the MongoDB catalogue record. It lives on the same
book_embeddings row as the vector and is rebuilt in the same refresh step (load_all.load_vectors,
refresh.refresh_book), so it carries the same source_version.

What is indexed (fixed before measuring, see tests/keyword_queries.json):
  weight A  title + author
  weight B  subject_people + subject_places (characters and places, real Open Library fields)
  weight D  description
NOT indexed: Open Library `subjects`, because the genre labels of tests/vector_queries.json were collected from
them -- indexing them would let full-text search see the answer key.

Query: the query's words joined with OR (lab 8 step 3); PostgreSQL adds English stemming and drops stop words
(SQLite FTS5 in the lab had no stop-word list). Fusion: reciprocal rank fusion, k = 60, two top-10 lists.
"""
import re
import statistics

from pgvector.psycopg import register_vector

from . import config
from .db import mongo, pg
from .embed import embed

RRF_K = 60
DEPTH = 10

# one SQL expression builds the tsvector from three text parameters (used by the loader and the refresh)
FTS_EXPR = ("setweight(to_tsvector('english', %s), 'A') || setweight(to_tsvector('english', %s), 'B') || "
            "setweight(to_tsvector('english', %s), 'D')")


def fts_fields(doc):
    """The three texts of FTS_EXPR, from one MongoDB catalogue record."""
    people_places = " ".join(doc.get("subject_people", []) + doc.get("subject_places", []))
    return f"{doc['title']} {doc['author']}", people_places, doc["description"]


def or_query(text):
    """'Sherlock Holmes stories' -> 'Sherlock | Holmes | stories' (letters and digits only, so the
    to_tsquery syntax cannot break)."""
    words = re.findall(r"[A-Za-z0-9]+", text)
    return " | ".join(words) if words else None


def fts_search(conn, text, k=DEPTH):
    q = or_query(text)
    if q is None:
        return []
    rows = conn.execute("""SELECT book_id FROM book_embeddings, to_tsquery('english', %s) q
                           WHERE fts @@ q ORDER BY ts_rank_cd(fts, q) DESC, book_id LIMIT %s""", (q, k)).fetchall()
    return [r[0] for r in rows]


def vector_search(conn, qvec, k=DEPTH):
    return [r[0] for r in conn.execute("SELECT book_id FROM book_embeddings ORDER BY embedding <=> %s, book_id LIMIT %s",
                                       (qvec, k)).fetchall()]


def rrf(lists, k=RRF_K):
    """Lab 8: a book at rank r in a list gets 1/(k + r) from that list; ties broken by id."""
    score = {}
    for ranking in lists:
        for rank, doc in enumerate(ranking, start=1):
            score[doc] = score.get(doc, 0) + 1 / (k + rank)
    return sorted(score, key=lambda d: (-score[d], d))


HYBRID_SQL = """
WITH q AS (SELECT to_tsquery('english', %(tsq)s) AS tsq),
vec AS (SELECT book_id, row_number() OVER (ORDER BY embedding <=> %(v)s, book_id) AS r
        FROM book_embeddings ORDER BY embedding <=> %(v)s, book_id LIMIT %(depth)s),
fts AS (SELECT book_id, row_number() OVER (ORDER BY ts_rank_cd(fts, q.tsq) DESC, book_id) AS r
        FROM book_embeddings, q WHERE fts @@ q.tsq
        ORDER BY ts_rank_cd(fts, q.tsq) DESC, book_id LIMIT %(depth)s),
fused AS (SELECT book_id, sum(1.0 / (%(k)s + r)) AS score
          FROM (SELECT * FROM vec UNION ALL SELECT * FROM fts) x GROUP BY book_id)
SELECT f.book_id, b.title, b.copies_available, f.score
FROM fused f JOIN books b USING (book_id)
WHERE (%(available)s = false OR b.copies_available > 0)
ORDER BY f.score DESC, f.book_id LIMIT %(limit)s"""


def hybrid_search(text, limit=5, available_only=False):
    """The product query: ONE SQL statement -- vector list, full-text list, RRF, joined with the business
    table `books` (optionally only books that can be borrowed now)."""
    with pg() as conn:
        register_vector(conn)
        return conn.execute(HYBRID_SQL, {"tsq": or_query(text) or "", "v": embed([text])[0], "depth": DEPTH,
                                         "k": RRF_K, "available": available_only, "limit": limit}).fetchall()


# ---------- measurement --------------------------------------------------------------------
def _metrics(results, relevant_sets, denom):
    rec, rr = [], []
    for ids, rel in zip(results, relevant_sets):
        hits = [i in rel for i in ids]
        rec.append(sum(hits[:5]) / denom(rel))
        rr.append(next((1 / (n + 1) for n, ok in enumerate(hits) if ok), 0))
    return {"recall@5": round(statistics.mean(rec), 4), "MRR@10": round(statistics.mean(rr), 4)}


def run():
    """Vector vs full-text vs RRF on two labelled sets written before this code:
    20 paraphrased genre queries (tests/vector_queries.json) and 10 keyword queries (tests/keyword_queries.json)."""
    import json
    sets = {
        "genre_queries (20, paraphrased)": json.loads((config.ROOT / "tests" / "vector_queries.json").read_text())["queries"],
        "keyword_queries (10)": json.loads((config.ROOT / "tests" / "keyword_queries.json").read_text())["queries"],
    }
    books = list(mongo().books.find({}, {"genre": 1, "author": 1}))
    out = {"settings": {"rrf_k": RRF_K, "list_depth": DEPTH, "fts": "title+author A, people+places B, description D; "
                        "OR query, english config; subjects not indexed"}}
    with pg() as conn:
        register_vector(conn)
        conn.execute("SET hnsw.ef_search = 100")
        for name, qs in sets.items():
            if "genre" in qs[0]:
                rel = [{b["_id"] for b in books if b["genre"] == q["genre"]} for q in qs]
                denom = lambda r: 5                               # same definition as vector_bench (20 relevant)
            else:
                rel = [{b["_id"] for b in books if b["author"] == q["author"]} for q in qs]
                denom = lambda r: min(5, len(r))
            vecs = embed([q["text"] for q in qs])
            v = [vector_search(conn, x) for x in vecs]
            f = [fts_search(conn, q["text"]) for q in qs]
            h = [rrf([a, b])[:DEPTH] for a, b in zip(v, f)]
            per_query = []
            for q, r, a, b, c in zip(qs, rel, v, f, h):
                per_query.append({"id": q["id"], "text": q["text"], "relevant": len(r),
                                  "hits@5 vector/fts/hybrid": [len(set(a[:5]) & r), len(set(b[:5]) & r), len(set(c[:5]) & r)],
                                  "fts_results": len(b)})
            out[name] = {"vector": _metrics(v, rel, denom), "full_text": _metrics(f, rel, denom),
                         "hybrid_rrf": _metrics(h, rel, denom),
                         "queries_with_no_fts_match": sum(1 for b in f if not b), "per_query": per_query}
        # the one-statement SQL version must give the same top-5 as the Python fusion
        same = 0
        allq = [q for qs in sets.values() for q in qs]
        for q in allq:
            py = rrf([vector_search(conn, embed([q["text"]])[0]), fts_search(conn, q["text"])])[:5]
            sql = [r[0] for r in hybrid_search(q["text"], limit=5)]
            same += py == sql
        out["sql_statement_matches_python_rrf"] = f"{same} / {len(allq)}"
    return out
