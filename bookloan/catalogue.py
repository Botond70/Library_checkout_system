"""The ONE write path for catalogue records (MongoDB = source of truth for the catalogue).

Every change sets `updated_at` and raises `version` by one in the same update, so a decision or a derived copy
can record which version it used (lab 10: lineage keeps the parent version). MongoDB has no triggers,
so all catalogue updates must go through this function.

Outbox in the document: the same single-document update also sets `refresh_pending: true`. A single-document
update is atomic in MongoDB, so a change can never be saved without its "derived copies need a refresh" marker
(the standalone server used here has no multi-document transactions, so a separate outbox collection could be
missed). refresh.relay() processes the marked records.
"""
from datetime import datetime, timezone

from .db import mongo


def update_book(book_id, changes):
    """Apply `changes` ($set) to one catalogue record. Returns the new version."""
    doc = mongo().books.find_one_and_update(
        {"_id": book_id},
        {"$set": {**changes, "updated_at": datetime.now(timezone.utc).isoformat(), "refresh_pending": True},
         "$inc": {"version": 1}},
        projection={"version": 1}, return_document=True)
    return doc["version"]
