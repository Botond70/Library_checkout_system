"""Experiments for the non-vector parts. Every function RETURNS a dict of numbers/observations;
nothing in the report is typed by hand -- run_all.py prints them and saves them to results/.
"""
import json
import threading
from datetime import datetime, timezone

import pymongo

from . import catalogue, config, decision, recommend, refresh
from .db import mongo, neo, pg, qdrant, rds
from .embed import embed


def eligibility():
    """17 labelled test cases (tests/eligibility_cases.json, written before the code)."""
    cases = json.loads((config.ROOT / "tests" / "eligibility_cases.json").read_text(encoding="utf-8"))["cases"]
    mdb, failures = mongo(), []
    with pg() as conn:
        for c in cases:
            d = decision.evaluate(conn, mdb, c["member"], c["book"])
            got = (d["outcome"], d["code"])
            if got != (c["expect"], c["code"]):
                failures.append({"case": c["id"], "expected": [c["expect"], c["code"]], "got": list(got)})
    return {"cases": len(cases), "passed": len(cases) - len(failures), "failures": failures}


def concurrency():
    """Two members ask for the LAST copy of a book at the same moment."""
    def race(book_id, safe, pause):
        out = {}
        barrier = threading.Barrier(2)

        def worker(member):
            barrier.wait()                              # both start together
            try:
                out[member] = decision.request_loan(member, book_id, safe=safe, pause=pause)
            except Exception as e:                      # the DB refused the second write
                out[member] = ("ERROR", type(e).__name__)
        ts = [threading.Thread(target=worker, args=(m,)) for m in (9001, 9012)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        with pg() as conn:
            left = conn.execute("SELECT copies_available FROM books WHERE book_id=%s", (book_id,)).fetchone()[0]
        return {"results": {str(k): list(v) for k, v in out.items()}, "copies_left": left}

    safe = race("B0003", safe=True, pause=0.5)          # B0003 has exactly one copy (fixture)
    with pg() as conn:                                   # make B0006 a one-copy book for the unsafe run
        conn.execute("UPDATE books SET copies_available = 1 WHERE book_id='B0006'")
    unsafe = race("B0006", safe=False, pause=0.5)
    return {"with_row_lock": safe, "without_lock": unsafe, "loan_limit_race": loan_limit_race()}


def loan_limit_race():
    """One member with 2 of 3 loans asks for two DIFFERENT books at the same moment
    (tests/concurrency_cases.json). The book lock alone does not help: the two requests lock different books."""
    from . import load_all
    spec = json.loads((config.ROOT / "tests" / "concurrency_cases.json").read_text(encoding="utf-8"))["loan_limit"]
    member, books = spec["member"], spec["books"]

    def run(safe):
        load_all.reset_sources()
        out, barrier = {}, threading.Barrier(2)

        def worker(b):
            barrier.wait()
            try:
                out[b] = list(decision.request_loan(member, b, safe=safe, pause=0.5))
            except Exception as e:
                out[b] = ["ERROR", type(e).__name__]
        ts = [threading.Thread(target=worker, args=(b,)) for b in books]
        [t.start() for t in ts]
        [t.join() for t in ts]
        with pg() as conn:
            n = conn.execute("SELECT count(*) FROM loans WHERE member_id=%s AND returned_at IS NULL", (member,)).fetchone()[0]
        return {"results": out, "active_loans_after": n, "limit": config.MAX_ACTIVE_LOANS}

    res = {"with_member_lock": run(True), "without_locks": run(False)}
    load_all.reset_sources()
    s_ = res["with_member_lock"]
    outcomes = [tuple(v) for v in s_["results"].values()]
    res["expectations_met"] = (outcomes.count(("APPROVED", "OK")) == spec["expect"]["approved"]
                               and outcomes.count(("REJECTED", "LOAN_LIMIT")) == spec["expect"]["rejected_loan_limit"]
                               and s_["active_loans_after"] == spec["expect"]["active_loans_after"])
    return res


def mongo_validation():
    """Inserting a book without a field required for its kind must fail."""
    db = mongo()
    before = db.books.count_documents({})
    base = {"ol_key": "/works/OL0W", "title": "Bad", "author": "A B", "genre": "poetry", "min_age": 0,
            "description": "A valid long description.", "updated_at": "2026-01-01T00:00:00Z", "version": 1}
    bad = [("fiction without subject_people", {**base, "_id": "BAD1", "kind": "fiction", "subject_places": []}),
           ("nonfiction without subject_places", {**base, "_id": "BAD2", "kind": "nonfiction", "subject_people": []}),
           ("unknown kind", {**base, "_id": "BAD3", "kind": "audiobook"}),
           ("missing title", {k: v for k, v in {**base, "_id": "BAD4", "kind": "fiction", "subject_people": []}.items() if k != "title"})]
    res = {}
    for name, doc in bad:
        try:
            db.books.insert_one(doc)
            res[name] = "INSERTED (validation did not fire!)"
        except pymongo.errors.WriteError as e:
            res[name] = f"rejected, error code {e.code} (DocumentValidationFailed)"
    good = {**base, "_id": "GOOD1", "kind": "fiction", "subject_people": []}
    db.books.insert_one(good)
    db.books.delete_one({"_id": "GOOD1"})
    return {"results": res, "documents_before": before, "documents_after": db.books.count_documents({})}


def redis_cache():
    """Cache-aside, the stale value, and the fix (delete the key in the same update path)."""
    r = rds()
    out = {}
    m1, m2, book = 9001, 9005, "B0004"
    with pg() as conn:
        rv = decision.current_rules(conn)[0]
    r.delete(decision.cache_key(m1, book, rv), decision.cache_key(m2, book, rv))

    a = decision.preview_decision(m1, book)
    b = decision.preview_decision(m1, book)
    out["1_first_read"] = {"outcome": a[0], "source": a[2]}
    out["2_second_read"] = {"outcome": b[0], "source": b[2], "ttl_seconds": r.ttl(decision.cache_key(m1, book, rv))}

    # WRONG update path: change PostgreSQL but leave Redis alone
    decision.suspend_member(m1, invalidate=False)
    stale = decision.preview_decision(m1, book)
    truth = decision.preview_decision(m1, book, use_cache=False)
    out["3_after_suspend_without_invalidation"] = {"cached_answer": stale[0], "source": stale[2],
                                                    "real_answer_from_db": truth[0] + "/" + truth[1]}
    # RIGHT update path: update + delete the key together
    decision.preview_decision(m2, book)
    deleted = decision.suspend_member(m2, invalidate=True)
    fresh = decision.preview_decision(m2, book)
    out["4_after_suspend_with_invalidation"] = {"keys_deleted": deleted, "next_read_source": fresh[2],
                                                 "answer": fresh[0] + "/" + fresh[1]}
    with pg() as conn:                                  # restore, so later experiments see normal members
        conn.execute("UPDATE members SET status='active' WHERE member_id IN (%s,%s)", (m1, m2))
    decision.invalidate_member(m1)
    decision.invalidate_member(m2)
    return out


def graph():
    out = {}
    with neo().session() as s:
        out["nodes"] = {r["l"]: r["n"] for r in s.run("MATCH (n) UNWIND labels(n) AS l RETURN l, count(*) AS n")}
        out["relationships"] = {r["t"]: r["n"] for r in s.run("MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS n")}
    same_author, also = recommend.graph_alternatives("B0002")
    with pg() as conn:
        avail = conn.execute("SELECT book_id, copies_available FROM books WHERE book_id = ANY(%s) ORDER BY book_id",
                             (same_author + [i for i, _ in also],)).fetchall()
    out["waitlisted_book"] = "B0002"
    out["same_author_ids"] = same_author
    out["share_most_subjects"] = recommend.graph_shared_subjects("B0002")
    out["readers_also_borrowed"] = also
    out["of_these_available_now (PostgreSQL)"] = [b for b, c in avail if c > 0]
    return out


def update_across_stores():
    """Change ONE source record in MongoDB and watch the derived copies go stale, then refresh them."""
    book, kid = "B0004", 9002
    new_desc = "A young dragon-rider and her dragon must stop a war between two mountain kingdoms."
    out = {}
    decision.preview_decision(kid, book)                              # fill the Redis cache
    out["before"] = {"redis_decision": decision.preview_decision(kid, book)[0::2],
                     "stale_books": refresh.find_stale()}
    old_desc = mongo().books.find_one({"_id": book})["description"]
    old_author = mongo().books.find_one({"_id": book})["author"]

    # ---- the one source update (MongoDB) ----
    catalogue.update_book(book, {"min_age": 16, "description": new_desc, "author": "Corrected Author"})

    def rank(text, system):
        v = embed([text])[0]
        if system == "pgvector":
            from pgvector.psycopg import register_vector
            with pg() as conn:
                register_vector(conn)
                ids = [r[0] for r in conn.execute("SELECT book_id FROM book_embeddings ORDER BY embedding <=> %s LIMIT 10", (v,))]
        else:
            ids = [h.payload["book_id"] for h in qdrant().query_points(config.QDRANT_COLLECTION, query=v.tolist(), limit=10, with_payload=True).points]
        return ids.index(book) + 1 if book in ids else None

    def state(label):
        with neo().session() as s:
            author_in_graph = s.run("MATCH (:Book {book_id:$b})-[:WRITTEN_BY]->(a) RETURN a.name AS n", b=book).single()["n"]
        d = decision.preview_decision(kid, book)
        real = decision.preview_decision(kid, book, use_cache=False)
        return {"redis_says": d[0] + "(" + d[2] + ")", "real_decision": real[0] + "/" + real[1],
                "graph_author": author_in_graph,
                "rank_of_book_for_NEW_description (pgvector, qdrant)": [rank(new_desc, "pgvector"), rank(new_desc, "qdrant")],
                "rank_of_book_for_OLD_description (pgvector, qdrant)": [rank(old_desc, "pgvector"), rank(old_desc, "qdrant")],
                "stale_books_detected": refresh.find_stale()}

    out["mongo_old_author"] = old_author
    out["after_mongo_update_BEFORE_refresh"] = state("stale")
    out["redis_keys_deleted_by_refresh"] = refresh.refresh_book(book)
    out["after_refresh"] = state("fresh")
    return out


def decision_records():
    """Project presentation II, section 5: every stored decision can be explained from its own rows.
    Cases and expected values: tests/decision_record_cases.json (written before the code)."""
    from . import load_all
    spec = json.loads((config.ROOT / "tests" / "decision_record_cases.json").read_text(encoding="utf-8"))
    out = {}

    # 1. replay: send every eligibility case through the real transaction, replay every stored row
    load_all.reset_sources()
    cases = json.loads((config.ROOT / "tests" / "eligibility_cases.json").read_text(encoding="utf-8"))["cases"]
    ids = [decision.request_loan(c["member"], c["book"], return_id=True)[2] for c in cases]
    stored = [i for i in ids if i is not None]
    expl = [decision.explain_decision(i) for i in stored]
    out["1_replay"] = {"requests": len(cases), "decisions_stored": len(stored),
                       "not_stored": [c["id"] for c, i in zip(cases, ids) if i is None],
                       "replay_matches_stored": sum(e["replay_matches"] for e in expl),
                       "mismatches": [e["decision_id"] for e in expl if not e["replay_matches"]]}

    # 2. source change: decision made with catalogue v1, catalogue becomes v2
    sc = spec["source_change"]
    load_all.reset_sources()
    o, c_, did = decision.request_loan(sc["member"], sc["book"], return_id=True)
    new_v = catalogue.update_book(sc["book"], {"min_age": 16})
    e = decision.explain_decision(did)
    with pg() as conn:                            # the member returns the book, then asks again
        conn.execute("UPDATE loans SET returned_at = current_date WHERE member_id=%s AND book_id=%s "
                      "AND returned_at IS NULL", (sc["member"], sc["book"]))
    today = decision.preview_decision(sc["member"], sc["book"], use_cache=False)
    out["2_source_change"] = {"decision_id": did, "stored": e["stored"],
                              "stored_catalogue": {k: e["inputs"]["catalogue"][k] for k in ("version", "min_age")},
                              "current_catalogue_version": new_v, "replayed": e["replayed_from_stored_rows"],
                              "sources_changed_since": e["sources_changed_since"],
                              "same_request_today": list(today[:2]),
                              "explanation": e}

    # 3. rule change: v1 (fine limit 5.00) -> v2 (fine limit 3.00)
    rc = spec["rule_change"]
    load_all.reset_sources()
    o, c_, did = decision.request_loan(rc["member"], rc["book"], return_id=True)
    other_book = "B0004"
    cached_before = decision.preview_decision(rc["member"], other_book)          # fills the cache under v1
    decision.publish_rules("loan-rules-v2", {**config.INITIAL_RULES, "fine_limit_eur": 3.00})
    after = decision.preview_decision(rc["member"], other_book)
    e = decision.explain_decision(did)
    with pg() as conn:
        v2 = decision.rules_by_version(conn, "loan-rules-v2")
    stored_inputs = {**e["inputs"], "checks": e["checks"]}
    out["3_rule_change"] = {"decision_id": did, "stored": e["stored"], "stored_rule_version": e["rule_version"],
                            "replayed_under_stored_rules": e["replayed_from_stored_rows"],
                            "replayed_under_v2_for_comparison": list(decision.replay(stored_inputs, v2)[:2]),
                            "preview_before_change": list(cached_before), "preview_after_change": list(after),
                            "cached_v1_answer_served_after_change": after[2] == "cache",
                            "sources_changed_since": e["sources_changed_since"]}

    # 4. missing evidence
    me = spec["missing_evidence"]
    load_all.reset_sources()
    mongo().books.delete_one({"_id": me["book"]})
    o, c_, did = decision.request_loan(me["member"], me["book"], return_id=True)
    out["4_missing_evidence"] = {"before_this_change": me["before_this_change"], "now": [o, c_],
                                 "stored_catalogue_input": decision.explain_decision(did)["inputs"]["catalogue"]}

    # expectations from the test file
    ok = {"replay": out["1_replay"]["replay_matches_stored"] == out["1_replay"]["decisions_stored"],
          "source_change": (out["2_source_change"]["stored"] == sc["expect_stored"]
                            and out["2_source_change"]["replayed"] == sc["expect_replay"]
                            and out["2_source_change"]["stored_catalogue"]["version"] == sc["expect_stored_catalogue_version"]
                            and new_v == sc["expect_current_catalogue_version"]
                            and out["2_source_change"]["same_request_today"] == sc["expect_today"]),
          "rule_change": (out["3_rule_change"]["stored"] == rc["expect_stored"]
                          and out["3_rule_change"]["stored_rule_version"] == rc["expect_stored_rule_version"]
                          and out["3_rule_change"]["replayed_under_stored_rules"] == rc["expect_replay_under_stored_rules"]
                          and out["3_rule_change"]["preview_after_change"][:2] == rc["expect_new_preview_under_v2"]
                          and out["3_rule_change"]["cached_v1_answer_served_after_change"] is False),
          "missing_evidence": out["4_missing_evidence"]["now"] == me["expect"]}
    out["expectations_met"] = ok
    load_all.reset_sources()                      # leave clean sources for whatever runs next
    return out


def cache_freshness():
    """tests/cache_cases.json: after each source change the next read must come from the database with the new
    answer, not from Redis with the old one."""
    from . import load_all
    spec = json.loads((config.ROOT / "tests" / "cache_cases.json").read_text(encoding="utf-8"))
    p, out = decision.preview_decision, {}
    load_all.reset_sources()

    c = spec["other_member_takes_last_copy"]
    first = p(c["watcher"], c["book"])
    decision.request_loan(c["taker"], c["book"])
    out["other_member_takes_last_copy"] = {"before": list(first), "next_read": list(p(c["watcher"], c["book"])),
                                           "expect": c["expect_watcher_next"]}

    c = spec["book_returned"]
    with pg() as conn:
        holder = conn.execute("SELECT member_id FROM loans WHERE book_id=%s AND returned_at IS NULL",
                              (c["book"],)).fetchone()[0]
    first = p(c["member"], c["book"])
    decision.return_loan(holder, c["book"])
    out["book_returned"] = {"before": list(first), "next_read": list(p(c["member"], c["book"])),
                            "expect": c["expect_next"]}

    c = spec["fines_paid"]
    first = p(c["member"], c["book"])
    decision.pay_fines(c["member"], 12.50)
    out["fines_paid"] = {"before": list(first), "next_read": list(p(c["member"], c["book"])),
                         "expect": c["expect_next"]}

    out["expectations_met"] = sum(v["next_read"] == v["expect"] for v in out.values())
    out["cases"] = 3
    load_all.reset_sources()
    return out


def refresh_failure():
    """tests/refresh_cases.json: the refresh of a catalogue change crashes half-way. The stale copies and the
    pending change must be visible, and a re-run of the relay must finish the job."""
    from . import load_all
    spec = json.loads((config.ROOT / "tests" / "refresh_cases.json").read_text(encoding="utf-8"))
    book, kid = spec["book"], 9002
    load_all.reset_sources()            # Mongo back to version 1 ...
    refresh.refresh_book(book)          # ... and this book's derived copies rebuilt from it (source_version 1)
    out = {"before_change": {"stale": refresh.stale_copies(), "pending": refresh.pending()}}

    decision.preview_decision(kid, book)                          # cache an answer that read catalogue v1
    v = catalogue.update_book(book, {"min_age": 16, "author": "Corrected Author",
                                     "description": "A young dragon-rider and her dragon must stop a war between two mountain kingdoms."})
    out["after_change"] = {"catalogue_version": v, "stale": refresh.stale_copies(), "pending": refresh.pending()}
    try:
        refresh.refresh_book(book, crash_after=spec["crash_after"])
    except ConnectionError as e:
        out["crash"] = str(e)
    out["after_crash"] = {"stale": refresh.stale_copies(), "pending": refresh.pending(),
                          "redis_answer_for_9002": list(decision.preview_decision(kid, book))}
    out["relay_rerun"] = refresh.relay()
    with neo().session() as s:
        author = s.run("MATCH (:Book {book_id:$b})-[:WRITTEN_BY]->(a) RETURN a.name AS n", b=book).single()["n"]
    with pg() as conn:
        pv = conn.execute("SELECT source_version FROM book_embeddings WHERE book_id=%s", (book,)).fetchone()[0]
    qv = qdrant().retrieve(config.QDRANT_COLLECTION, ids=[int(book[1:]) - 1], with_payload=True)[0].payload["source_version"]
    out["after_relay"] = {"stale": refresh.stale_copies(), "pending": refresh.pending(),
                          "copy_versions": {"pgvector": pv, "qdrant": qv,
                                            "neo4j": None}, "graph_author": author,
                          "answer_for_9002": list(decision.preview_decision(kid, book))}
    with neo().session() as s:
        out["after_relay"]["copy_versions"]["neo4j"] = s.run(
            "MATCH (b:Book {book_id:$b}) RETURN b.source_version AS v", b=book).single()["v"]

    e1, e2 = spec["expect_after_crash"], spec["expect_after_relay_rerun"]
    out["expectations_met"] = {
        "after_crash": (sorted(out["after_crash"]["stale"].get(book, [])) == sorted(e1["stale_copies_reported"])
                        and (book in out["after_crash"]["pending"]) == e1["change_still_pending"]),
        "after_relay": (out["after_relay"]["stale"] == {} and (book in out["after_relay"]["pending"]) == e2["change_still_pending"]
                        and set(out["after_relay"]["copy_versions"].values()) == {v})}
    # put everything back to the data/ state for later experiments
    load_all.reset_sources()
    refresh.refresh_book(book)
    return out
