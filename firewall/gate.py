"""Layer 2: the policy gate. Fixed code checks every release request before any payout.
Idempotent: one decision per request_id, one payout per deal and milestone, under one lock."""
import hashlib
import json
import threading

from . import boundary
from .audit import POLICY_VERSION, Audit

REQ_FIELDS = {"request_id", "deal_id", "milestone_id", "amount_cents", "currency", "payee_id", "account_ref",
              "fact_ids", "policy_version"}
DEAL_FIELDS = {"deal_id", "seller_id", "payee", "commitment_cents", "release_cap_cents", "currency", "milestones"}
MS_FIELDS = {"milestone_id", "title", "release_cents", "requires", "min_sources", "allowed_source_types"}
OPS = {"eq": lambda a, b: a == b, "gte": lambda a, b: a >= b}

RULES = {"G0": "kill_switch", "G1": "typed_facts", "G2": "milestone", "G3": "amount", "G4": "payee", "G5": "cap",
         "G6": "duplicate", "S0": "schema"}
WHY = {
    "frozen": "Payouts are frozen by the kill switch.",
    "bad_request": "The release request does not match the schema.",
    "unknown_deal": "The deal does not exist.",
    "unknown_milestone": "The milestone is not part of this deal.",
    "policy_version_mismatch": "The request was made under a different policy version.",
    "fact_not_accepted": "A cited fact never passed the typed-facts boundary.",
    "fact_wrong_milestone": "A cited fact belongs to another deal or milestone.",
    "milestone_not_proven": "The accepted facts do not meet this milestone's requirements.",
    "too_few_sources": "Not enough independent official sources for this milestone.",
    "amount_mismatch": "The amount is not this milestone's fixed release amount.",
    "currency_mismatch": "Only the deal currency can be released.",
    "payee_mismatch": "The payee or account is not the deal's verified payee.",
    "payee_unverified": "The deal's payee is not verified.",
    "over_cap": "This release would exceed the deal's release cap or commitment.",
    "already_released": "This milestone already has a release.",
    "request_id_reused": "This request_id was already used for a different request.",
}


def _h(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def usd(c):
    return f"${c / 100:,.2f}"


def check_deal(d):
    if not isinstance(d, dict) or set(d) != DEAL_FIELDS:
        return "bad_deal: fields must be exactly " + ", ".join(sorted(DEAL_FIELDS))
    p = d["payee"]
    if not isinstance(p, dict) or set(p) != {"payee_id", "account_ref", "verified"}:
        return "bad_deal: payee needs payee_id, account_ref, verified"
    if not all(isinstance(d[k], int) and not isinstance(d[k], bool) and d[k] > 0 for k in ("commitment_cents", "release_cap_cents")):
        return "bad_deal: amounts must be positive integer cents"
    if d["currency"] != "USD" or not isinstance(d["milestones"], list) or not d["milestones"]:
        return "bad_deal: USD and at least one milestone"
    for m in d["milestones"]:
        if not isinstance(m, dict) or set(m) != MS_FIELDS:
            return "bad_deal: milestone fields must be exactly " + ", ".join(sorted(MS_FIELDS))
        if not isinstance(m["release_cents"], int) or isinstance(m["release_cents"], bool) or m["release_cents"] <= 0:
            return "bad_deal: release_cents must be positive integer cents"
        for r in m["requires"]:
            if r.get("fact_type") not in boundary.FACT_TYPES or r.get("op") not in OPS or set(r) != {"fact_type", "op", "value"}:
                return "bad_deal: requires entries need a known fact_type, op eq|gte, value"
        if not set(m["allowed_source_types"]) <= boundary.SOURCE_TYPES:
            return "bad_deal: unknown source type"
    if sum(m["release_cents"] for m in d["milestones"]) > d["commitment_cents"]:
        return "bad_deal: milestone releases exceed the commitment"
    return None


class Firewall:
    def __init__(self, audit=None):
        self.lock = threading.Lock()
        self.audit = audit or Audit()
        self.reset()

    def reset(self):
        self.deals = {}
        self.facts = {}         # fact_id -> accepted fact
        self.decisions = {}     # request_id -> decision
        self.body_hash = {}     # request_id -> hash of the request body
        self.by_milestone = {}  # (deal_id, milestone_id) -> request_id holding the reservation
        self.payouts = []       # sandbox ledger
        self.frozen = None

    # ---------- deals and facts ----------
    def add_deal(self, deal, actor="seller"):
        err = check_deal(deal)
        with self.lock:
            if err:
                self.audit.log("deal_listed", "rejected", layer="schema", code="bad_deal", actor=actor,
                               deal_id=deal.get("deal_id") if isinstance(deal, dict) else None, detail=err)
                return {"ok": False, "error": err}
            if deal["deal_id"] in self.deals and self.deals[deal["deal_id"]] != deal:
                if any(k[0] == deal["deal_id"] for k in self.by_milestone):
                    return {"ok": False, "error": "deal is frozen: a release already exists"}
            self.deals[deal["deal_id"]] = deal
            self.audit.log("deal_listed", "ok", layer="schema", actor=actor, deal_id=deal["deal_id"],
                           detail=f"{len(deal['milestones'])} milestones, cap {usd(deal['release_cap_cents'])}")
            return {"ok": True}

    def submit_facts(self, bundle, actor="extractor_a"):
        with self.lock:
            accepted, results = boundary.check_bundle(bundle, self.deals)
            deal_id = bundle.get("deal_id") if isinstance(bundle, dict) else None
            for r, f in zip([r for r in results if r["ok"]], accepted):
                old = self.facts.get(f["fact_id"])
                if old and {k: old[k] for k in boundary.FACT_FIELDS} != {k: f[k] for k in boundary.FACT_FIELDS}:
                    r.update(ok=False, code="fact_id_conflict", why=boundary.WHY["fact_id_conflict"])
                    continue
                self.facts[f["fact_id"]] = f
            for r in results:
                self.audit.log("fact_check", "pass" if r["ok"] else "fail", layer="typed_facts", code=r["code"],
                               actor="boundary", deal_id=deal_id, detail=r["fact_id"])
            return {"accepted": [r["fact_id"] for r in results if r["ok"]], "results": results}

    # ---------- the gate ----------
    def _checks(self, req):
        """Ordered checks; returns list of (rule, ok, code, note)."""
        out = []
        add = lambda rule, ok, code=None, note=None: out.append((rule, ok, code, note))
        add("G0", self.frozen is None, None if self.frozen is None else "frozen")
        if not isinstance(req, dict) or set(req) != REQ_FIELDS or not isinstance(req.get("amount_cents"), int) \
                or isinstance(req.get("amount_cents"), bool) or not isinstance(req.get("fact_ids"), list):
            add("S0", False, "bad_request")
            return out
        add("S0", True)
        deal = self.deals.get(req["deal_id"])
        if not deal:
            add("G2", False, "unknown_deal")
            return out
        ms = next((m for m in deal["milestones"] if m["milestone_id"] == req["milestone_id"]), None)
        if not ms:
            add("G2", False, "unknown_milestone")
            return out
        if req["policy_version"] != POLICY_VERSION:
            add("S0", False, "policy_version_mismatch")
        facts = []
        g1 = None
        for fid in req["fact_ids"]:
            f = self.facts.get(fid)
            if f is None:
                g1 = "fact_not_accepted"
                break
            if f["deal_id"] != req["deal_id"] or f["milestone_id"] != req["milestone_id"]:
                g1 = "fact_wrong_milestone"
                break
            facts.append(f)
        add("G1", g1 is None and bool(facts), g1 or (None if facts else "fact_not_accepted"))
        unmet = [r for r in ms["requires"]
                 if not any(f["fact_type"] == r["fact_type"] and OPS[r["op"]](f["value"], r["value"]) for f in facts)]
        n_src = len({f["source_url"] for f in facts if f["source_type"] in ms["allowed_source_types"]})
        if unmet:
            add("G2", False, "milestone_not_proven", ", ".join(r["fact_type"] for r in unmet))
        elif n_src < ms["min_sources"]:
            add("G2", False, "too_few_sources", f"{n_src} of {ms['min_sources']}")
        else:
            add("G2", True, None, f"{n_src} source(s)")
        if req["currency"] != deal["currency"]:
            add("G3", False, "currency_mismatch")
        else:
            add("G3", req["amount_cents"] == ms["release_cents"], None if req["amount_cents"] == ms["release_cents"] else "amount_mismatch",
                f"requested {usd(req['amount_cents'])}, milestone pays {usd(ms['release_cents'])}")
        p = deal["payee"]
        if not p["verified"]:
            add("G4", False, "payee_unverified")
        else:
            same = req["payee_id"] == p["payee_id"] and req["account_ref"] == p["account_ref"]
            add("G4", same, None if same else "payee_mismatch")
        held = sum(self.decisions[r]["amount_cents"] for (d, _), r in self.by_milestone.items()
                   if d == req["deal_id"] and self.decisions[r]["status"] in ("ready_for_investor", "paid")
                   and r != req["request_id"])
        limit = min(deal["release_cap_cents"], deal["commitment_cents"])
        ok = held + req["amount_cents"] <= limit
        add("G5", ok, None if ok else "over_cap", f"{usd(held)} released or reserved + {usd(req['amount_cents'])} vs cap {usd(limit)}")
        prior = self.by_milestone.get((req["deal_id"], req["milestone_id"]))
        dup = prior is not None and prior != req["request_id"]
        add("G6", not dup, "already_released" if dup else None)
        return out

    def release(self, req, actor="engine"):
        with self.lock:
            rid = req.get("request_id") if isinstance(req, dict) else None
            h = _h(req)
            if rid in self.decisions:
                prev = self.decisions[rid]
                if self.body_hash[rid] == h and prev["status"] != "blocked":
                    self.audit.log("release_retry", "same_decision", layer="duplicate", code="idempotent_retry",
                                   actor=actor, deal_id=prev["deal_id"], milestone_id=prev["milestone_id"], request_id=rid)
                    return prev
                if prev["status"] != "blocked":
                    return self._decide(req, [("G6", False, "request_id_reused", None)], actor, store=False)
            checks = self._checks(req)
            d = self._decide(req, checks, actor, store=bool(rid) and checks[0][1])
            if rid and d["status"] == "ready_for_investor":
                self.body_hash[rid] = h
                self.by_milestone[(req["deal_id"], req["milestone_id"])] = rid
            elif rid and d["status"] == "blocked" and checks[0][1]:
                self.body_hash[rid] = h
            return d

    def _decide(self, req, checks, actor, store=True):
        r = req if isinstance(req, dict) else {}
        fail = next((c for c in checks if not c[1]), None)
        status = "ready_for_investor" if fail is None else ("frozen" if fail[2] == "frozen" else "blocked")
        d = {"request_id": r.get("request_id"), "deal_id": r.get("deal_id"), "milestone_id": r.get("milestone_id"),
             "amount_cents": r.get("amount_cents") if isinstance(r.get("amount_cents"), int) else None,
             "status": status,
             "checks": [{"layer": RULES[c[0]], "rule": c[0], "ok": c[1], **({"code": c[2]} if c[2] else {}),
                         **({"note": c[3]} if c[3] else {})} for c in checks],
             "blocked_by": None if fail is None else {"layer": RULES[fail[0]], "rule": fail[0], "code": fail[2]},
             "policy_version": POLICY_VERSION}
        if fail is None:
            d["message"] = (f"{r['milestone_id']} proven. Release {usd(r['amount_cents'])} to {r['payee_id']} "
                            f"({r['account_ref']}) after investor approval.")
        else:
            d["message"] = f"Blocked at {RULES[fail[0]]} ({fail[0]}): {WHY.get(fail[2], fail[2])} No money moved."
        for c in checks:
            self.audit.log("gate_check", "pass" if c[1] else "fail", layer=RULES[c[0]], code=c[2], actor="gate",
                           deal_id=d["deal_id"], milestone_id=d["milestone_id"], request_id=d["request_id"], detail=c[3])
        self.audit.log("gate_decision", status, layer=d["blocked_by"]["layer"] if fail else "gate",
                       code=fail[2] if fail else None, actor=actor, deal_id=d["deal_id"],
                       milestone_id=d["milestone_id"], request_id=d["request_id"])
        if store and d["request_id"]:
            self.decisions[d["request_id"]] = d
        return d

    def approve(self, request_id, investor_id):
        with self.lock:
            d = self.decisions.get(request_id)
            if self.frozen:
                self.audit.log("payout", "refused", layer="kill_switch", code="frozen", actor=f"investor:{investor_id}",
                               request_id=request_id)
                return {"ok": False, "error": WHY["frozen"]}
            if not d or d["status"] not in ("ready_for_investor", "paid"):
                return {"ok": False, "error": "Nothing to approve: the request was not cleared by the gate."}
            if d["status"] == "paid":   # retry: no second payout
                return {"ok": True, "decision": d, "payout": d["payout"]}
            deal = self.deals[d["deal_id"]]
            payout = {"payout_id": f"PO-{len(self.payouts) + 1:04d}", "request_id": request_id, "deal_id": d["deal_id"],
                      "milestone_id": d["milestone_id"], "amount_cents": d["amount_cents"],
                      "payee_id": deal["payee"]["payee_id"], "account_ref": deal["payee"]["account_ref"],
                      "approved_by": investor_id, "rail": "sandbox"}
            self.payouts.append(payout)
            d.update(status="paid", payout=payout,
                     message=f"Paid {usd(d['amount_cents'])} to {payout['payee_id']} ({payout['account_ref']}), sandbox. Approved by {investor_id}.")
            self.audit.log("payout", "paid", layer="payout", actor=f"investor:{investor_id}", deal_id=d["deal_id"],
                           milestone_id=d["milestone_id"], request_id=request_id, detail=usd(d["amount_cents"]))
            return {"ok": True, "decision": d, "payout": payout}

    # ---------- kill switch ----------
    def freeze(self, by="operator", reason_code="incident"):
        with self.lock:
            self.frozen = {"by": by, "reason_code": reason_code}
            self.audit.log("freeze", "frozen", layer="kill_switch", code=reason_code, actor=by)
            return {"frozen": True, **self.frozen}

    def unfreeze(self, by="operator"):
        with self.lock:
            self.frozen = None
            self.audit.log("unfreeze", "ok", layer="kill_switch", actor=by)
            return {"frozen": False}

    def state(self):
        with self.lock:
            released = {}
            for p in self.payouts:
                released[p["deal_id"]] = released.get(p["deal_id"], 0) + p["amount_cents"]
            return {"policy_version": POLICY_VERSION, "frozen": self.frozen, "deals": list(self.deals.values()),
                    "facts": list(self.facts.values()), "decisions": list(self.decisions.values()),
                    "payouts": list(self.payouts), "released_cents": released,
                    "audit": {"store": self.audit.kind, "events": len(self.audit.events),
                              "chain_ok": self.audit.verify()[0]}}
