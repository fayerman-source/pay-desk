"""MongoDB audit log and payment ledger mirror.

audit_events: insert-only from this app (no update or delete calls anywhere in the code).
payments: unique index on (run_id, key), a second guard against a duplicate payment.
Writes go through a background queue so a slow database never holds the ledger lock.
"""
import os
import queue
import threading

import extract  # loads .env

URI = os.environ.get("MONGODB_URI") or "mongodb://127.0.0.1:27017"
DB = os.environ.get("MONGODB_DB", "paydesk")


class Mongo:
    def __init__(self):
        from pymongo import ASCENDING, MongoClient
        self.client = MongoClient(URI, serverSelectionTimeoutMS=3000, appname="pay-desk")
        self.db = self.client[DB]
        self.db.payments.create_index([("run_id", ASCENDING), ("key", ASCENDING)], unique=True)
        self.db.audit_events.create_index([("run_id", ASCENDING), ("seq", ASCENDING)], unique=True)
        self.kind = "atlas" if "mongodb.net" in URI else "local"
        self.q = queue.Queue()
        self.errors = 0
        threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self):
        from pymongo.errors import DuplicateKeyError
        while True:
            coll, doc = self.q.get()
            try:
                self.db[coll].insert_one(doc)
            except DuplicateKeyError:
                pass
            except Exception:
                self.errors += 1
            finally:
                self.q.task_done()

    def sink(self, coll, doc):
        self.q.put((coll, dict(doc)))

    def trail(self, run_id, invoice=None, limit=500):
        self.q.join()  # show what has been written, not what is queued
        f = {"run_id": run_id}
        if invoice:
            f["invoice"] = invoice
        return list(self.db.audit_events.find(f, {"_id": 0}).sort("seq", 1).limit(limit))

    def counts(self):
        return {"audit_events": self.db.audit_events.estimated_document_count(),
                "payments": self.db.payments.estimated_document_count()}


def connect():
    try:
        m = Mongo()
        m.client.admin.command("ping")
        return m
    except Exception as e:
        print("MongoDB unavailable, audit stays in memory:", str(e)[:120], flush=True)
        return None
