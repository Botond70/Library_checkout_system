"""The loan decision service.

A loan request ends in one of four decisions:  APPROVED / WAITLISTED / REJECTED / NEEDS_REVIEW.
NEEDS_REVIEW means evidence is missing (e.g. no catalogue record): a librarian decides, the program does not guess.

Stores used by the decision:
  PostgreSQL : member status, fines, active loans, stock, the CURRENT RULE SET; the transaction that saves the
               loan + the decision record
  MongoDB    : the book's min_age (flexible catalogue record)
  Redis      : cache of the decision (cache-aside, with TTL; the key contains the rule version)
Neo4j and the vector stores are used afterwards to suggest ALTERNATIVES (see recommend.py).

The decision is split in two on purpose:
  read_inputs()  reads every value the rules need, each with its source id and version
  apply_rules()  a PURE function of (inputs, rule params) -> outcome, reason, failed rule, checks
Live decisions and replay() of an old decision use the SAME apply_rules(), so a stored decision can be
recomputed from its stored row alone (Project presentation II, section 5).

Rule order (the first rule that fails decides; documented in tests/eligibility_cases.json):
  r1 member exists  r2 book exists  r3 member active  r4 fines <= limit  r5 active loans < limit
  r6 not already holding this book  r7 catalogue record present (else NEEDS_REVIEW) and age >= min_age
  r8 copy available ? APPROVED : WAITLISTED
"""
import json
import time
from datetime import date, datetime, timezone

from psycopg.types.json import Jsonb

from . import config
from .db import mongo, pg, rds


# ---------- rule sets (versioned, stored in PostgreSQL) --------------------------------------
def current_rules(conn):
    """(rule_version, params) of the current rule set. Read inside the decision's own transaction."""
    return conn.execute("SELECT rule_version, params FROM rule_sets WHERE valid_to IS NULL").fetchone()


def rules_by_version(conn, rule_version):
    return conn.execute("SELECT params FROM rule_sets WHERE rule_version=%s", (rule_version,)).fetchone()[0]


def publish_rules(rule_version, params):
    """A rule change = close the current rule set and add a new one, in ONE transaction.
    The partial unique index one_current_rule_set refuses a second current row."""
    with pg() as conn:
        conn.execute("UPDATE rule_sets SET valid_to = now() WHERE valid_to IS NULL")
        conn.execute("INSERT INTO rule_sets (rule_version, params) VALUES (%s, %s)", (rule_version, Jsonb(params)))


# ---------- 1. read the inputs (with source ids and versions) --------------------------------
def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def read_inputs(conn, mdb, member_id, book_id, lock=False):
    """Read every value the rules use. lock=True takes a row lock on the book (SELECT ... FOR UPDATE),
    used inside the real transaction. Returns a JSON-ready dict (it is stored as decisions.inputs)."""
    inputs = {"reference_date": config.REFERENCE_DATE.isoformat()}

    # lock=True locks the MEMBER row too: the loan limit is a per-member rule, so two requests of the same
    # member (for different books) must be serialised. Lock order is always member -> book (no deadlock).
    m = conn.execute("SELECT status, fines_eur, birth_date, version FROM members WHERE member_id=%s"
                     + (" FOR UPDATE" if lock else ""), (member_id,)).fetchone()
    inputs["member"] = {"source": "postgres.members", "id": member_id, "found": m is not None}
    if m:
        inputs["member"].update(status=m[0], fines_eur=float(m[1]), birth_date=m[2].isoformat(), version=m[3])

    b = conn.execute("SELECT copies_available, version FROM books WHERE book_id=%s" + (" FOR UPDATE" if lock else ""),
                     (book_id,)).fetchone()
    inputs["stock"] = {"source": "postgres.books", "id": book_id, "found": b is not None}
    if b:
        inputs["stock"].update(copies_available=b[0], version=b[1])

    if m and b:
        active = [r[0] for r in conn.execute(
            "SELECT loan_id, book_id FROM loans WHERE member_id=%s AND returned_at IS NULL ORDER BY loan_id",
            (member_id,)).fetchall()]
        holds = conn.execute("SELECT loan_id FROM loans WHERE member_id=%s AND book_id=%s AND returned_at IS NULL",
                             (member_id, book_id)).fetchone()
        inputs["loans"] = {"source": "postgres.loans", "active_loan_ids": active,
                           "holding_loan_id": holds[0] if holds else None}
        doc = mdb.books.find_one({"_id": book_id}, {"min_age": 1, "version": 1, "updated_at": 1})   # <- MongoDB part
        inputs["catalogue"] = {"source": "mongodb.library.books", "id": book_id, "found": doc is not None}
        if doc:
            inputs["catalogue"].update(min_age=doc["min_age"], version=doc.get("version"),
                                       updated_at=_iso(doc.get("updated_at")))
    return inputs


# ---------- 2. apply the rules (pure: no database access) -------------------------------------
def whole_years(birth, ref):
    """Whole years between two dates (same result as PostgreSQL's EXTRACT(YEAR FROM age(ref, birth)))."""
    return ref.year - birth.year - ((ref.month, ref.day) < (birth.month, birth.day))


def apply_rules(inputs, params):
    """Returns (outcome, reason_code, failed_rule, checks). `checks` lists every rule that was evaluated,
    with the value it looked at and the limit it compared against."""
    checks = []

    def check(rule, ok, value=None, limit=None):
        checks.append({"rule": rule, "value": value, "limit": limit, "pass": bool(ok)})
        return ok

    mem, stock = inputs["member"], inputs["stock"]
    if not check("r1_member_exists", mem["found"], mem["id"]):
        return "REJECTED", "MEMBER_NOT_FOUND", "r1_member_exists", checks
    if not check("r2_book_exists", stock["found"], stock["id"]):
        return "REJECTED", "BOOK_NOT_FOUND", "r2_book_exists", checks
    if not check("r3_member_active", mem["status"] == "active", mem["status"], "active"):
        return "REJECTED", "SUSPENDED", "r3_member_active", checks
    if not check("r4_fines", mem["fines_eur"] <= params["fine_limit_eur"], mem["fines_eur"], params["fine_limit_eur"]):
        return "REJECTED", "UNPAID_FINES", "r4_fines", checks
    n_active = len(inputs["loans"]["active_loan_ids"])
    if not check("r5_active_loans", n_active < params["max_active_loans"], n_active, params["max_active_loans"]):
        return "REJECTED", "LOAN_LIMIT", "r5_active_loans", checks
    holding = inputs["loans"]["holding_loan_id"]
    if not check("r6_not_holding", holding is None, holding):
        return "REJECTED", "ALREADY_BORROWED", "r6_not_holding", checks
    cat = inputs["catalogue"]
    if not check("r7_catalogue_present", cat["found"], cat["id"]):
        return "NEEDS_REVIEW", "CATALOGUE_MISSING", "r7_catalogue_present", checks   # missing evidence: no guess
    age = whole_years(date.fromisoformat(mem["birth_date"]), date.fromisoformat(inputs["reference_date"]))
    if not check("r7_age", age >= cat["min_age"], age, cat["min_age"]):
        return "REJECTED", "AGE_RESTRICTED", "r7_age", checks
    if not check("r8_copy_available", stock["copies_available"] > 0, stock["copies_available"], 1):
        return "WAITLISTED", "NO_COPIES", "r8_copy_available", checks
    return "APPROVED", "OK", None, checks


def evaluate(conn, mdb, member_id, book_id, lock=False):
    """Read the inputs and apply the CURRENT rule set.
    Returns a dict: outcome, code, failed_rule, rule_version, params, inputs (inputs include the checks)."""
    rule_version, params = current_rules(conn)
    inputs = read_inputs(conn, mdb, member_id, book_id, lock=lock)
    outcome, code, failed, checks = apply_rules(inputs, params)
    inputs["checks"] = checks
    return {"outcome": outcome, "code": code, "failed_rule": failed, "rule_version": rule_version,
            "params": params, "inputs": inputs}


def replay(inputs, params):
    """Recompute a stored decision from its stored inputs only (no live reads)."""
    outcome, code, failed, _ = apply_rules(inputs, params)
    return outcome, code, failed


# ---------- Redis: cache-aside read of a decision --------------------------------------------
def cache_key(member_id, book_id, rule_version):
    """The rule version is part of the key: after a rule change the old answers are simply never read again."""
    return f"loan:{rule_version}:{member_id}:{book_id}:decision"


def preview_decision(member_id, book_id, use_cache=True):
    """What would the decision be right now? (read only, nothing is saved in PostgreSQL)
    Cache-aside: look in Redis first; on a miss compute from PostgreSQL+MongoDB and store with a TTL.
    Returns (outcome, code, source) where source is 'cache' or 'db'."""
    r = rds()
    with pg() as conn:
        rule_version, _ = current_rules(conn)
        key = cache_key(member_id, book_id, rule_version)
        if use_cache:
            hit = r.get(key)
            if hit:
                d = json.loads(hit)
                return d["outcome"], d["code"], "cache"
        d = evaluate(conn, mongo(), member_id, book_id)
    if use_cache:
        r.set(key, json.dumps({"outcome": d["outcome"], "code": d["code"], "rule_version": rule_version,
                               "catalogue_version": d["inputs"].get("catalogue", {}).get("version"),
                               "refreshed_at": datetime.now(timezone.utc).isoformat()}),
              ex=config.DECISION_TTL_SECONDS)
    return d["outcome"], d["code"], "db"


def invalidate_member(member_id):
    """Delete every cached decision of one member, under any rule version."""
    r = rds()
    return sum(r.delete(k) for k in r.scan_iter(f"loan:*:{member_id}:*:decision"))


def invalidate_book(book_id):
    """Delete every cached decision about one book, under any rule version."""
    r = rds()
    return sum(r.delete(k) for k in r.scan_iter(f"loan:*:*:{book_id}:decision"))


def suspend_member(member_id, invalidate=True):
    """Update the source (PostgreSQL). With invalidate=True the derived Redis entries are deleted in
    the same function, so the next read reloads the new decision."""
    with pg() as conn:
        conn.execute("UPDATE members SET status='suspended' WHERE member_id=%s", (member_id,))
    return invalidate_member(member_id) if invalidate else 0


# Every change to data a decision depends on goes through a function that also deletes the affected cache
# entries (lecture 9: keep derived copies current after a source change). Before, returns and fine payments
# had no function at all -- they were plain SQL, and the cached answer stayed wrong until its TTL ran out.
def return_loan(member_id, book_id):
    """The member returns a book: close the loan and put the copy back, in one transaction.
    Invalidates the member (loan count changed) and the book (stock changed)."""
    with pg() as conn:
        closed = conn.execute("UPDATE loans SET returned_at = current_date WHERE member_id=%s AND book_id=%s "
                              "AND returned_at IS NULL RETURNING loan_id", (member_id, book_id)).fetchone()
        if closed is None:
            return None
        conn.execute("UPDATE books SET copies_available = copies_available + 1 WHERE book_id=%s", (book_id,))
    invalidate_member(member_id)
    invalidate_book(book_id)
    return closed[0]


def pay_fines(member_id, amount_eur):
    """Record a payment (fines never go below 0). Invalidates the member's cached decisions."""
    with pg() as conn:
        conn.execute("UPDATE members SET fines_eur = greatest(fines_eur - %s, 0) WHERE member_id=%s",
                     (amount_eur, member_id))
    return invalidate_member(member_id)


# ---------- the real transaction -----------------------------------------------------------
def request_loan(member_id, book_id, safe=True, pause=0.0, return_id=False):
    """Decide and, if approved, lend -- all in ONE PostgreSQL transaction, together with the decision record
    (outcome, reason, failed rule, rule version, inputs with source ids + versions).
    safe=True : lock the member row and the book row (SELECT ... FOR UPDATE), so two requests for the last
                copy, or two requests of one member near the loan limit, are processed one after the other.
    safe=False: no lock (only used in the concurrency experiment to show what the lock prevents).
    pause     : seconds to sleep between the check and the write (makes the race easy to trigger)."""
    mdb = mongo()
    decision_id = None
    with pg() as conn:                      # leaving the 'with' block commits (or rolls back on error)
        d = evaluate(conn, mdb, member_id, book_id, lock=safe)
        if pause:
            time.sleep(pause)
        req_id = None
        if d["code"] != "MEMBER_NOT_FOUND":   # loan_requests.member_id is a foreign key
            req_id = conn.execute("INSERT INTO loan_requests (member_id, book_id) VALUES (%s,%s) RETURNING request_id",
                                  (member_id, book_id)).fetchone()[0]
        if d["outcome"] == "APPROVED":
            conn.execute("INSERT INTO loans (member_id, book_id, loaned_at, due_at) "
                         "VALUES (%s,%s,current_date,current_date + %s)", (member_id, book_id, d["params"]["loan_days"]))
            conn.execute("UPDATE books SET copies_available = copies_available - 1 WHERE book_id=%s", (book_id,))
        if req_id:
            decision_id = conn.execute(
                "INSERT INTO decisions (request_id, outcome, reason_code, failed_rule, rule_version, inputs) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING decision_id",
                (req_id, d["outcome"], d["code"], d["failed_rule"], d["rule_version"], Jsonb(d["inputs"]))).fetchone()[0]
    invalidate_member(member_id)            # member's loan count changed -> every cached answer of this member
    if d["outcome"] == "APPROVED":
        invalidate_book(book_id)            # stock changed -> every cached answer about this book
    if return_id:
        return d["outcome"], d["code"], decision_id
    return d["outcome"], d["code"]


# ---------- explaining one stored decision ---------------------------------------------------
def explain_decision(decision_id):
    """Explain a decision from its stored rows only, then say which of its sources changed since."""
    with pg() as conn:
        row = conn.execute("""SELECT d.decision_id, d.decided_at, d.outcome, d.reason_code, d.failed_rule,
                                     d.rule_version, r.params, d.inputs, q.member_id, q.book_id
                              FROM decisions d JOIN loan_requests q USING (request_id)
                              JOIN rule_sets r USING (rule_version)
                              WHERE d.decision_id = %s""", (decision_id,)).fetchone()
        if row is None:
            return None
        did, at, outcome, code, failed, rv, params, inputs, member_id, book_id = row
        now_rv, _ = current_rules(conn)
        cur_member = conn.execute("SELECT version FROM members WHERE member_id=%s", (member_id,)).fetchone()
        cur_book = conn.execute("SELECT version FROM books WHERE book_id=%s", (book_id,)).fetchone()
    cur_cat = mongo().books.find_one({"_id": book_id}, {"version": 1})

    changed = []
    def cmp(name, stored, current):
        if stored is not None and stored != current:
            changed.append(f"{name}: v{stored} -> v{current}")
    cmp("postgres.members/" + str(member_id), inputs["member"].get("version"), cur_member and cur_member[0])
    cmp("postgres.books/" + book_id, inputs["stock"].get("version"), cur_book and cur_book[0])
    if "catalogue" in inputs:
        cmp("mongodb.books/" + book_id, inputs["catalogue"].get("version"), cur_cat and cur_cat.get("version"))
    if rv != now_rv:
        changed.append(f"rules: {rv} -> {now_rv}")

    r_out, r_code, _ = replay(inputs, params)
    return {"decision_id": did, "decided_at": at.isoformat(), "member_id": member_id, "book_id": book_id,
            "stored": [outcome, code], "failed_rule": failed, "rule_version": rv, "rule_params": params,
            "inputs": {k: v for k, v in inputs.items() if k != "checks"}, "checks": inputs["checks"],
            "replayed_from_stored_rows": [r_out, r_code], "replay_matches": [r_out, r_code] == [outcome, code],
            "sources_changed_since": changed}
