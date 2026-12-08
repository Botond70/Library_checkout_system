# What changed since Project presentation I, and why

Each change below names the gap it closes, the lecture/lab it builds on, what was changed, the before/after result
(printed by `python -m bookloan.run_all`, saved in `results/results.json`), and what it still does not handle.
The test cases for each change were written in `tests/` before the code. "Before" numbers come from running the
original code (commit `f97dd55`); its outputs are kept in `h/baseline/`.

## Summary

| # | Change | Builds on | Before → after | Result key |
|---|---|---|---|---|
| 1 | Explainable, versioned decision records; missing evidence → `NEEDS_REVIEW` | lecture 11, lab 10 | replayable from stored rows: 0 → **18 / 18**; missing catalogue: APPROVED → **NEEDS_REVIEW** | `8_decision_records` |
| 2 | Member row lock: the loan limit holds under concurrent requests | lecture 8, lab 9 | concurrent requests near the limit: **4** loans (limit 3) → **3** | `5_…loan_limit_race` |
| 3 | Every write path invalidates the cached decisions it affects | lecture 9, lab 9 | stale cache answers after a source change: **3 / 3 → 0 / 3** | `9_cache_freshness` |
| 4 | Versioned lineage on every derived copy, outbox marker, re-runnable relay | lab 10, lecture 9 | stale copies seen after a crashed refresh: **0 of 3 → 3 of 3**; fixed by `relay()` | `10_refresh_failure` |
| 5 | Hybrid search (full-text + vector, RRF) | lab 8, lecture 11 | keyword recall@5 **0.74 → 0.94**; paraphrase recall@5 **0.58 → 0.51** (worse) | `11_hybrid_search` |

Everything that existed before (19 eligibility cases, Mongo validation, Redis demo, graph, last-copy race, vector
benchmark, update across stores) gives the same results as before; only timings and planner cost estimates differ.

---

## 1. Explainable, versioned decision records (+ no guessing when evidence is missing)

**Builds on:** lecture 11 (versioned rules, explaining a decision later), lab 10 (lineage records the parent version).

### Why
Before, a stored decision was only `outcome, reason_code, decided_at`. That meant:
* After a source change, an old decision could not be explained. Member 9002 (age 10) was APPROVED for B0004 while it
  had `min_age 0`. Once the catalogue said 16, re-running the rules gave REJECTED, which contradicted the stored row,
  and nothing showed that the old answer had been correct for the data it used.
* The limits (`FINE_LIMIT_EUR`, `MAX_ACTIVE_LOANS`) were Python constants. Editing them silently changed how every
  old decision read, and no decision said which rules it used.
* **Missing evidence was guessed.** If the MongoDB catalogue record was missing, `min_age` fell back to 0. A
  10-year-old was APPROVED for B0001, an 18+ book (checked with the old code, saved in `h/baseline/gap_B_before.txt`).

### What changed
| Where | Change |
|---|---|
| `sql/schema.sql` | New `rule_sets(rule_version, params JSONB, valid_from, valid_to)`; a partial unique index allows only one current rule set. `decisions` gains `failed_rule`, `rule_version` (FK) and `inputs JSONB`. `members` and `books` gain `version`, raised by a `BEFORE UPDATE` trigger. Outcome `NEEDS_REVIEW` added. |
| `bookloan/mongo_schema.py`, `load_all.py` | Catalogue records carry a required `version` (starts at 1). The loader seeds `loan-rules-v1` from `config.INITIAL_RULES`. |
| `bookloan/catalogue.py` (new) | `update_book()` is the single write path for catalogue records: `$set` + `updated_at` + `$inc version`. MongoDB has no triggers, so the version bump lives here. |
| `bookloan/decision.py` | Split into `read_inputs()` (every value with its source id and version) and a **pure** `apply_rules(inputs, params)` that records each check (rule, value, limit, pass). `request_loan` saves the rule version, the failed rule and the inputs in the same transaction as the loan. New `replay()`, `explain_decision()`, `publish_rules()`. A missing catalogue record gives `NEEDS_REVIEW / CATALOGUE_MISSING`. The Redis key now contains the rule version. |
| `bookloan/experiments.py` | New `decision_records()` (result `8_decision_records`); `reset_sources()` in `load_all.py` makes it independent of the order the experiments run in. |

Design choices:
* **Inputs as JSONB, not columns.** Which values are read depends on the rules (an unknown member has no fines).
  JSONB keeps the snapshot as one record and stays queryable (`inputs->'catalogue'->>'version'`).
* **One pure rule function** for both live decisions and replay. Replay that matches is only meaningful if it is
  the same code.
* **Rules are read inside the decision's transaction**, so a rule change cannot land between reading the rules and
  saving the decision.

### Result (`8_decision_records`)
| Test | Before | After |
|---|---|---|
| Stored decisions whose outcome can be recomputed from the stored row alone | 0 (no inputs stored) | **18 / 18** (19 requests; the unknown member 99999 cannot be stored because `loan_requests.member_id` is a foreign key) |
| Old decision after the catalogue change (9002 → B0004, `min_age` 0 → 16) | stored APPROVED, today REJECTED, no explanation | stored APPROVED, replayed APPROVED from catalogue **v1** (`min_age 0`); `sources_changed_since` lists `mongodb.books/B0004: v1 -> v2`; after returning the book, today's request is REJECTED/AGE_RESTRICTED |
| Rule change v1 → v2 (fine limit 5.00 → 3.00), member 9005 with exactly 5.00 | old decision would look wrong after editing `config.py` | stored `loan-rules-v1`, replayed APPROVED; under v2 the same inputs give REJECTED/UNPAID_FINES; new preview REJECTED; the v1 cached answer is **not** served |
| Missing catalogue record (9002, age 10 → B0001, 18+) | **APPROVED / OK** (guessed min_age 0) | **NEEDS_REVIEW / CATALOGUE_MISSING**, stored input `catalogue.found = false` |

All four expectations in `tests/decision_record_cases.json` were met. The 19 eligibility cases still pass 19/19, and
every earlier experiment gives the same result as before.

One correction during testing: the first run of the source-change case got `ALREADY_BORROWED` for "today",
because the member still held the book, and r6 comes before the age rule. The setup now returns the book first. The
expected values were not changed.

### What it still does not handle
* **Snapshot, not history.** The decision stores the values it used. PostgreSQL keeps no history of `members`, so the
  member row cannot be reconstructed at an arbitrary past time.
* **The Mongo read is outside the PostgreSQL transaction.** A catalogue change between the read and the commit can be
  *detected* (the stored version is older) but is not prevented.
* The approved loan's own stock decrement bumps `books.version`, so `explain_decision` always reports the stock as
  changed after an approval.
* Read-only previews (`preview_decision`) are not recorded; only `request_loan` writes decisions.
* The version bump in MongoDB depends on all writes going through `catalogue.update_book()`.

---

## 2. The loan limit holds under concurrent requests

**Builds on:** lecture 8 (concurrent work made safe: row locks, lock order), lab 9 (lock with a lease).

### Why
`request_loan` locked only the **book** row (`SELECT … FOR UPDATE`). That protects the last copy, but the loan limit
is a per-**member** rule. A member with 2 of 3 loans who asks for two *different* books at the same moment takes two
different book locks, both transactions count 2 active loans, and both approve. Unlike stock, which is protected by
`CHECK (copies_available >= 0)`, nothing in the database catches this, so the bug is silent.

Reproduced with the old code (`h/baseline/gap_C_before.txt`): member 9007 → B0004 and B0006 at the same moment:
both APPROVED, **4 active loans, limit 3**.

### What changed
| Where | Change |
|---|---|
| `bookloan/decision.py` `read_inputs` | With `lock=True`, the member row is locked too (`SELECT … FROM members … FOR UPDATE`). It is read before the book, so every transaction takes its locks in the same order, member → book, which rules out deadlocks between two loan requests. |
| `tests/concurrency_cases.json` (new) | The race case and its expected result, written before the fix. |
| `bookloan/experiments.py` | `loan_limit_race()`, reported inside `5_concurrency_last_copy.loan_limit_race`, runs the race with and without locks. |

### Result
| Race: member 9007 (2 loans, limit 3) → B0004 and B0006 at the same moment, 0.5 s between check and write | Approved | Active loans after |
|---|---|---|
| without locks (the old behaviour) | 2 | **4** (limit broken, no error) |
| with the member lock | 1 (the other: REJECTED / LOAN_LIMIT) | **3** |

The fix was stable over 3 separate runs before it went into `run_all`. The existing last-copy race is unchanged (one
APPROVED, one WAITLISTED, 0 copies left).

### What it still does not handle
* The limit is enforced by the application's lock only. There is no database-level guard like the stock `CHECK`, so a
  write that bypasses `request_loan` (e.g. manual SQL) can still exceed it. A trigger could enforce it, but the limit is
  now versioned in `rule_sets`, so the trigger would have to read the current rule set.
* The member lock also serialises a member's requests for unrelated books. That is harmless at library scale.

### Also fixed along the way
* `load_all.reset_sources()` (added in change 1) first re-ran `schema.sql`, which also dropped the derived
  `book_embeddings` table. The vector benchmark that ran after it then failed with 0 rows. It now resets the
  business rows in place and leaves derived copies alone.
* The Neo4j "same author" query had no `ORDER BY`, so the same ids came back in a different order on each run.
  It now orders by id, so the results repeat exactly.

---

## 3. Cached decisions are deleted by every change they depend on

**Builds on:** lecture 9 (keeping derived copies current after a source change), lab 9 (cache-aside with a TTL).

### Why
The Redis cache was only invalidated in two places: `suspend_member`, and `request_loan`, which deleted only the
requester's own key. Every other change to the data a decision depends on left the cached answer wrong until the
300 s TTL ran out. There was also no function for returning a book or paying fines; both could only be done with
plain SQL.

Run against the **original code** (a git worktree of commit `f97dd55`; output in `h/baseline/gap_D_before.txt`):

| Source change | Cached answer served next | Truth |
|---|---|---|
| another member takes the last copy of B0003 | APPROVED (cache) | WAITLISTED |
| the only copy of B0002 is returned | WAITLISTED (cache) | APPROVED |
| member 9004 pays the 12.50 fine | REJECTED / UNPAID_FINES (cache) | APPROVED |

### What changed
| Where | Change |
|---|---|
| `decision.request_loan` | After an approval, deletes every cached answer **about the book** (`invalidate_book`), not just the requester's own key. It also deletes every cached answer of the member, since their loan count changed. |
| `decision.return_loan` (new) | Closes the loan and puts the copy back in one transaction, then invalidates the member and the book. |
| `decision.pay_fines` (new) | Lowers the fines (never below 0) and invalidates the member. |
| cache key | `loan:{rule_version}:{member}:{book}:decision` (from change 1), so a rule change makes every older answer unreachable. |
| `tests/cache_cases.json`, `experiments.cache_freshness()` | The three cases above (result `9_cache_freshness`). |

### Result
**3 / 3** cases: the next read after the change comes from the database with the new answer (WAITLISTED, APPROVED,
APPROVED). With the original code it was 0 / 3.

### What it still does not handle
* **Discipline, not enforcement.** Invalidation happens in the write functions. A plain SQL `UPDATE` still leaves the
  cache stale until the TTL expires. A PostgreSQL trigger with `NOTIFY` and a listener that deletes keys would catch
  every write, but needs a process that is always running.
* **Cache-aside race.** A reader that computed the old answer just before the write commits can store it in Redis just
  after the key was deleted. The TTL (300 s) limits how long that can last. Storing the source versions in the cached
  value and checking them on read would close the gap, at the cost of one more PostgreSQL read per cache hit.
* A catalogue change in MongoDB invalidates the cache only when `refresh_book` runs; change 4 makes that step reliable.

---

## 4. Derived copies: versioned lineage, an outbox, and a re-runnable refresh

**Builds on:** lab 10 (lineage with parent version, outbox + relay, "processed only up to the version just read"),
lecture 9 (derived copies after a source change).

### Why
* `find_stale()` compared MongoDB's `updated_at` with the **pgvector** row's `refreshed_at` only. Qdrant, Neo4j and
  Redis were never checked.
* `refresh_book()` updated pgvector → Qdrant → Neo4j → Redis one after another. If it failed half-way, nothing
  recorded that the change still had to be propagated.
* Comparing timestamps from two different clocks (the application's and MongoDB's) is fragile; versions are not.

Run against the **original code** (`h/baseline/gap_E_before.txt`): change B0004 (min_age 16, new author, new text),
then crash the refresh after the pgvector step:

```
find_stale() after the change: ['B0004']
refresh_book crashed: qdrant unreachable (simulated crash)
find_stale() after the crash: []                       <- reports everything fresh
neo4j author: Arthur Conan Doyle                       <- stale
redis answer for 9002: APPROVED (cache) | truth: REJECTED/AGE_RESTRICTED   <- stale
```

### What changed
| Where | Change |
|---|---|
| `catalogue.update_book` | The same single-document write also sets `refresh_pending: true`. A single-document update is atomic in MongoDB, so a change cannot be saved without its marker. The standalone server used here has no multi-document transactions, so a separate outbox collection could be missed. |
| derived copies | Each copy records the catalogue `source_version` it was built from: `book_embeddings.source_version`, the Qdrant payload, the Neo4j `Book.source_version`, and `catalogue_version` inside the cached Redis decision. |
| `refresh.stale_copies()` | Per book, lists **every** copy whose `source_version` is lower than the record's `version` (the lab 10 check `parent_version < version`). `find_stale()` is now built on it. |
| `refresh.refresh_book` | Each step writes the version it used, so re-running is harmless. The outbox marker is cleared with `update_one({_id, version: v}, …)`, so a change that arrives during the refresh stays pending. |
| `refresh.relay()` (new) | Refreshes every pending record. A failure leaves that record pending for the next run. |
| `tests/refresh_cases.json`, `experiments.refresh_failure()` | The crash case (result `10_refresh_failure`). |

### Result (`10_refresh_failure`)
| Moment | Stale copies reported for B0004 | Pending |
|---|---|---|
| after the change | pgvector, qdrant, neo4j, redis | yes |
| after the crash (after pgvector) | **qdrant, neo4j, redis** (old code: none) | **yes** |
| after `relay()` | none; all copies at source_version 2; graph author corrected; 9002 now REJECTED/AGE_RESTRICTED | no |

### What it still does not handle
* **Nothing runs the relay automatically.** Until someone calls `relay()`, the stale copies are *visible*, but stale
  answers are still served; after the crash the cache still said APPROVED. A scheduled job or a Redis Stream consumer
  (lab 9) would close that window.
* `stale_copies()` reads every Qdrant point and Neo4j node. That is fine for 420 books; a large catalogue would need
  the pending list alone, or an index on the version.
* Business-table changes in PostgreSQL (members, stock) are not in this outbox; the cache handles them through the
  write functions of change 3.
* A record deleted from MongoDB leaves its derived copies in place. The decision handles a missing record (change 1),
  but the vectors and the graph still contain the book.

---

## 5. Hybrid search: full-text + vector, fused with RRF (measured; mixed result)

**Builds on:** lab 8 (BM25 full-text, OR query, reciprocal rank fusion with k = 60, recall/MRR on labelled queries),
lecture 11 (improving retrieval and measuring the change).

### Why
Recall@5 on the labelled genre queries was 0.58, and only meaning was searched. A library user often types a name
("Stephen King", "Percy Jackson"), and a sentence embedding is not built to match exact names.

### What changed
| Where | Change |
|---|---|
| `sql/schema.sql`, `load_all.load_vectors` | `book_embeddings.fts tsvector` + a GIN index: title + author (weight A), characters + places (B), description (D). |
| `refresh.refresh_book` | Rebuilds `fts` in the same statement as the vector, so the full-text copy carries the same `source_version` (change 4). |
| `bookloan/hybrid.py` (new) | `fts_search` (words joined with OR, as in lab 8; English stemming and stop words), `rrf` (k = 60, two top-10 lists), and `hybrid_search`: **one SQL statement** that builds both lists, fuses them and joins `books` for availability. `run()` is the measurement (result `11_hybrid_search`). |
| `tests/keyword_queries.json` (new) | 10 keyword queries labelled by the `author` field, with the settings above, written **before** the code ran. |

The Open Library `subjects` are deliberately **not** indexed: the genre labels were collected from those subjects, so
indexing them would let full-text search see the answer key.

### Result (`11_hybrid_search`; settings fixed before measuring, no tuning afterwards)
| Labelled set | Measure | Vector (before) | Full-text | Hybrid RRF |
|---|---|---|---|---|
| 20 paraphrased genre queries | recall@5 | **0.58** | 0.30 | 0.51 |
| | MRR@10 | **0.775** | 0.415 | 0.7725 |
| 10 keyword queries | recall@5 | 0.74 | **0.98** | 0.94 |
| | MRR@10 | 0.90 | 0.95 | **1.00** |

The one-statement SQL version returns the same top-5 as the Python fusion for 30 / 30 queries. Recall@5 on the
genre set is relevant-in-top-5 / 5 (the same definition as `vector_bench`); on the keyword set it is
relevant-in-top-5 / min(5, books by that author).

**Hybrid search is not a universal win.** It raises keyword recall@5 from 0.74 to 0.94 and puts a relevant book
first for every keyword query, but it lowers recall@5 on the paraphrased queries from 0.58 to 0.51.

### One wrong result explained: which stage caused it
*"a comic-book story told in drawings and panels"* (label: graphic novel): the vector list had 5 / 5 graphic novels in
its top-5; hybrid had 2 / 5. The cause is the **full-text stage**. The OR query `'comic' | 'book' | 'stori' | 'told' |
'draw' | 'panel'` matches single generic words, and the title weight A ranks *Stories of Your Life*, *The Graveyard
**Book***, *The **Book** Thief* and two Sherlock Holmes collections highest. RRF gives that weak list the same weight
as the strong vector list. Likewise, for *"easy recipes for bread, cakes and pastries at home"* the word "home" in
*Miss Peregrine's **Home** for Peculiar Children* ranks 1st in full-text and 2nd after fusion.

### How it is used
The "similar books" recommendations (`recommend.py`) still use the vector search: they compare one description with
others, which is the paraphrase case where vectors win. `hybrid_search` is the search for queries users type.

### What it still does not handle
* **Generic words in OR queries.** The query should require more than one matching word, or give the full-text list a
  lower weight in the fusion. Either change would have to be measured on *new* labelled queries; tuning it on these
  30 would fit the test set.
* Choosing hybrid or vector **by query type** (short names vs sentences) looks promising from these numbers, but it
  was not tested; that would also be tuning after seeing the results.
* Hybrid search exists only in PostgreSQL. Doing the same in Qdrant would need sparse vectors, so the
  pgvector–Qdrant comparison still covers vector search only.
* 10 keyword queries is a small set. Their labels (same author) do not cover title-only queries.
