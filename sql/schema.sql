-- PostgreSQL = system of record for the BUSINESS entities and DECISIONS.
-- (Reason: loans and stock need transactions, constraints and joins.)
DROP TABLE IF EXISTS book_embeddings, decisions, loan_requests, loans, books, members, rule_sets CASCADE;
DROP FUNCTION IF EXISTS bump_version() CASCADE;
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE members (
    member_id   INT PRIMARY KEY,
    name        TEXT NOT NULL,
    birth_date  DATE NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('active', 'suspended')),
    fines_eur   NUMERIC(6,2) NOT NULL DEFAULT 0 CHECK (fines_eur >= 0),
    version     INT  NOT NULL DEFAULT 1        -- raised by a trigger on every UPDATE (see bump_version)
);

-- Only the business facts about a book live here (stock, title). The flexible catalogue
-- record (description, format-specific fields, age rating) lives in MongoDB.
CREATE TABLE books (
    book_id           TEXT PRIMARY KEY,
    title             TEXT NOT NULL,
    genre             TEXT NOT NULL,
    copies_total      INT  NOT NULL CHECK (copies_total >= 1),
    copies_available  INT  NOT NULL,
    version           INT  NOT NULL DEFAULT 1,  -- raised by a trigger on every UPDATE
    CHECK (copies_available >= 0 AND copies_available <= copies_total)   -- stock can never go negative
);

CREATE TABLE loans (
    loan_id     SERIAL PRIMARY KEY,
    member_id   INT  NOT NULL REFERENCES members(member_id),
    book_id     TEXT NOT NULL REFERENCES books(book_id),
    loaned_at   DATE NOT NULL,
    due_at      DATE NOT NULL,
    returned_at DATE
);
-- A member cannot hold the same book twice at the same time.
CREATE UNIQUE INDEX one_active_loan_per_book ON loans (member_id, book_id) WHERE returned_at IS NULL;

CREATE TABLE loan_requests (
    request_id   SERIAL PRIMARY KEY,
    member_id    INT  NOT NULL REFERENCES members(member_id),
    book_id      TEXT NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Versioned rules (lecture 11): the limits that decide are DATA with a version, not code constants.
-- A rule change closes the current row (valid_to) and inserts a new one; old decisions keep their version.
CREATE TABLE rule_sets (
    rule_version TEXT PRIMARY KEY,                 -- e.g. 'loan-rules-v1'
    params       JSONB NOT NULL,                   -- {"max_active_loans": 3, "fine_limit_eur": 5.00, ...}
    valid_from   TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_to     TIMESTAMPTZ                       -- NULL = the current rule set
);
-- at most ONE current rule set (same idea as lab 10: one current value per fact)
CREATE UNIQUE INDEX one_current_rule_set ON rule_sets ((true)) WHERE valid_to IS NULL;

-- A decision must be explainable later from its own row (Project presentation II, section 5).
CREATE TABLE decisions (
    decision_id  SERIAL PRIMARY KEY,
    request_id   INT NOT NULL UNIQUE REFERENCES loan_requests(request_id),
    outcome      TEXT NOT NULL CHECK (outcome IN ('APPROVED', 'WAITLISTED', 'REJECTED', 'NEEDS_REVIEW')),
    reason_code  TEXT NOT NULL,
    failed_rule  TEXT,                             -- 'r7_age' ...; NULL when every rule passed
    rule_version TEXT NOT NULL REFERENCES rule_sets(rule_version),
    inputs       JSONB NOT NULL,                   -- every value used, with source id + version, and each check
    decided_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- DERIVED copy of the Mongo descriptions (pgvector). Keeps source id + refresh time.
CREATE TABLE book_embeddings (
    book_id      TEXT PRIMARY KEY REFERENCES books(book_id),   -- source id
    genre        TEXT NOT NULL,                                 -- metadata for filtering
    embedding    vector(384) NOT NULL,
    source_version INT NOT NULL DEFAULT 1,                      -- catalogue version this row was built from
    fts          tsvector,                                      -- full-text copy (hybrid.py), same refresh
    refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Version bump on every UPDATE, so a derived copy or a decision can say which version it used
-- (lab 10: lineage records the parent version). A trigger also catches ad-hoc SQL updates.
CREATE FUNCTION bump_version() RETURNS trigger AS $$
BEGIN NEW.version := OLD.version + 1; RETURN NEW; END $$ LANGUAGE plpgsql;
CREATE TRIGGER members_version BEFORE UPDATE ON members FOR EACH ROW EXECUTE FUNCTION bump_version();
CREATE TRIGGER books_version   BEFORE UPDATE ON books   FOR EACH ROW EXECUTE FUNCTION bump_version();
