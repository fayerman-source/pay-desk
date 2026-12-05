"""Append-only audit log with a hash chain. Mirrors to MongoDB when available.

Each event carries the hash of the previous one, so an edited or deleted event is
detectable with verify(). Tamper-evident, not tamper-proof: the app only inserts.
"""
import datetime as dt
import hashlib
import json
import os
import queue
import threading

POLICY_VERSION = "2026-12-05"
FIELDS = ["seq", "ts", "deal_id", "milestone_id", "request_id", "layer", "action", "result", "code", "actor",
          "policy_version", "prev_hash"]


def _hash(ev):
    body = json.dumps({k: ev.get(k) for k in FIELDS + ["detail"]}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


class Audit:
    def __init__(self, mongo_uri=None, db="orbitpay"):
        self.lock = threading.Lock()
        self.events = []
        self.coll = None
        self.q = queue.Queue()
        self.errors = 0
        uri = mongo_uri or os.environ.get("MONGODB_URI") or "mongodb://127.0.0.1:27017"
        try:
            if uri == "memory":
                raise RuntimeError("memory only")
            from pymongo import ASCENDING, MongoClient
            c = MongoClient(uri, serverSelectionTimeoutMS=2000, appname="orbitpay-firewall")
            c.admin.command("ping")
            self.coll = c[db].audit_events
            self.coll.create_index([("chain", ASCENDING), ("seq", ASCENDING)], unique=True)
            self.kind = "atlas" if "mongodb.net" in uri else "local"
            threading.Thread(target=self._worker, daemon=True).start()
        except Exception:
            self.kind = "memory"
        self.chain = dt.datetime.now(dt.timezone.utc).strftime("chain-%Y%m%d-%H%M%S-%f")

    def _worker(self):
        while True:
            doc = self.q.get()
            try:
                self.coll.insert_one(doc)
            except Exception:
                self.errors += 1
            finally:
                self.q.task_done()

    def log(self, action, result, *, layer=None, code=None, actor="gate", deal_id=None, milestone_id=None,
            request_id=None, detail=None):
        with self.lock:
            prev = self.events[-1]["hash"] if self.events else "0" * 64
            ev = {"seq": len(self.events) + 1, "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                  "deal_id": deal_id, "milestone_id": milestone_id, "request_id": request_id, "layer": layer,
                  "action": action, "result": result, "code": code, "actor": actor,
                  "policy_version": POLICY_VERSION, "prev_hash": prev, "detail": detail}
            ev["hash"] = _hash(ev)
            self.events.append(ev)
            if self.coll is not None:
                self.q.put({**ev, "chain": self.chain})
            return ev

    def verify(self, events=None):
        """Returns (ok, first_bad_seq)."""
        evs = self.events if events is None else events
        prev = "0" * 64
        for ev in evs:
            if ev.get("prev_hash") != prev or _hash(ev) != ev.get("hash"):
                return False, ev.get("seq")
            prev = ev["hash"]
        return True, None

    def read(self, deal_id=None, from_mongo=True):
        if from_mongo and self.coll is not None:
            self.q.join()
            f = {"chain": self.chain}
            if deal_id:
                f["deal_id"] = deal_id
            return list(self.coll.find(f, {"_id": 0, "chain": 0}).sort("seq", 1))
        return [e for e in self.events if not deal_id or e["deal_id"] == deal_id]
