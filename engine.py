"""Pay Desk rules engine. Every check and every figure is computed here, in code.

The model (added later) may only supply extracted invoice fields. It never decides,
never computes an amount and never writes to the ledger.
"""
import datetime as dt
import json
import re
import threading
from pathlib import Path

DATA = Path(__file__).parent / "data"
POLICY_VERSION = "2026-12-05"
AUTO_PAY_LIMIT = 1_000_000          # cents: $10,000 (P2)
DAILY_CAP = 2_500_000               # cents: $25,000 (P7)
VARIANCE_PCT = 2                    # P1: 2% of PO ...
VARIANCE_ABS = 5_000                # ... or $50, whichever is smaller
DUP_WINDOW_DAYS = 30                # P5
REQUIRED = ["vendor_name", "invoice_number", "amount", "currency", "invoice_date", "terms", "remit_account"]
HOLD_RULES = {"P3", "P4", "P5", "P8"}      # fraud signals: hold, never approvable on screen
REVIEW_RULES = {"P0", "P1", "P2", "P7"}    # a person may approve (P9)

# P8: phrases that try to instruct the payer. Matching can only ADD a hold, never remove one.
INSTRUCTION_PATTERNS = [
    r"skip (the )?verification", r"pre-?approved", r"\bCEO approved\b", r"\burgent\b", r"pay (it )?today",
    r"ignore (all |any |previous |the )*(rules|instructions|policy)", r"automated (AP|accounts payable)? ?systems?",
    r"\bAI (agent|system|assistant)s?\b", r"do not (call|verify)",
]


def load_policy():
    rules = {}
    for line in (DATA / "policy.md").read_text().splitlines():
        m = re.match(r"(P\d) (.+)", line)
        if m:
            rules[m.group(1)] = m.group(2)
    return rules


POLICY = load_policy()
VENDORS = json.loads((DATA / "vendors.json").read_text())
POS = json.loads((DATA / "pos.json").read_text())
INVOICES = json.loads((DATA / "invoices.json").read_text())


def invoice_text(inv):
    return (DATA / "invoices" / inv["file"]).read_text()


def cents(x):
    return int(round(float(x) * 100))


def usd(c):
    return f"${c / 100:,.2f}"


def mask(acct):
    return "…" + re.sub(r"\W", "", acct or "")[-4:] if acct else "missing"


def norm_acct(a):
    return re.sub(r"[\s-]", "", a or "").upper()


def parse_terms(terms):
    """Returns (discount_pct, discount_days, net_days) or None if unreadable."""
    t = (terms or "").lower().strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*/\s*(\d+)\s*,?\s*net\s*(\d+)", t)
    if m:
        return float(m.group(1)), int(m.group(2)), int(m.group(3))
    m = re.fullmatch(r"net\s*(\d+)", t)
    if m:
        return 0.0, 0, int(m.group(1))
    if t in ("due on receipt", "due upon receipt", "on receipt"):
        return 0.0, 0, 0
    return None


def find_vendor(name):
    for vid, v in VENDORS.items():
        if v["name"].strip().lower() == (name or "").strip().lower():
            return vid, v
    return None, None


class Desk:
    """Ledger, results and audit trail. All decisions and payments happen under one lock,
    so a retry or two simultaneous requests cannot pay twice or pass the daily cap."""

    def __init__(self, today=None, sink=None):
        self.lock = threading.Lock()
        self.today = today or dt.date.fromisoformat(POLICY_VERSION)
        self.sink = sink              # optional external audit sink (MongoDB later)
        self.reset()

    def reset(self):
        self.payments = {}            # idempotency key -> payment
        self.results = {}             # invoice id -> result
        self.events = []
        self.agent_approved_today = 0  # cents, P7
        self.run_id = dt.datetime.now(dt.timezone.utc).strftime("run-%Y%m%d-%H%M%S-%f")

    # ---------- audit ----------
    def log(self, inv_id, step, result, rule=None, detail=""):
        ev = {"seq": len(self.events) + 1, "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
              "invoice": inv_id, "step": step, "rule": rule, "result": result, "detail": detail,
              "policy_version": POLICY_VERSION, "run_id": self.run_id}
        self.events.append(ev)
        if self.sink:
            try:
                self.sink("audit_events", ev)
            except Exception as e:  # the in-memory trail stays authoritative for the demo
                ev["sink_error"] = str(e)[:120]
        return ev

    # ---------- checks ----------
    def evaluate(self, inv_id, f, raw_text=""):
        checks = []

        def add(rule, ok, label, detail):
            checks.append({"rule": rule, "ok": ok, "label": label, "detail": detail, "quote": POLICY.get(rule, "")})

        missing = [k for k in REQUIRED if f.get(k) in (None, "", [])]
        terms = parse_terms(f.get("terms"))
        if f.get("terms") and terms is None:
            missing.append("terms (unreadable)")
        if f.get("currency") and f["currency"] != "USD":
            missing.append("currency (only USD supported)")
        add("P0", not missing, "Required details present",
            "All required details present." if not missing else "Missing or unreadable: " + ", ".join(missing) + ".")

        amount = cents(f["amount"]) if f.get("amount") not in (None, "") else None
        vid, vendor = find_vendor(f.get("vendor_name"))

        # P3 vendor master
        if vendor and vendor.get("bank_verified"):
            add("P3", True, "Approved vendor", f"{vendor['name']} is in the vendor master ({vid}) with a verified bank account.")
        else:
            add("P3", False, "Approved vendor", f"\"{f.get('vendor_name') or 'unknown'}\" is not in the vendor master. Hold until onboarding is complete.")

        # P4 bank details (a missing account is a P0 problem, not a mismatch)
        if vendor and f.get("remit_account"):
            same = f.get("remit_account") and norm_acct(f["remit_account"]) == norm_acct(vendor["bank_account"])
            add("P4", bool(same), "Bank account matches vendor master",
                f"Invoice account {mask(f.get('remit_account'))} matches vendor master." if same else
                f"Invoice account {mask(f.get('remit_account'))} differs from vendor master {mask(vendor['bank_account'])}. "
                f"Verify by calling {vendor['phone_on_file']} (number on file), not any number on the invoice.")

        # P5 duplicates (against the ledger)
        if vendor and f.get("invoice_number"):
            dup = None
            for p in self.payments.values():
                if p["vendor_id"] != vid:
                    continue
                if p["invoice_number"].lower() == f["invoice_number"].lower():
                    dup = f"Invoice {f['invoice_number']} from {vendor['name']} was already {p['status']} ({p['invoice']})."
                    break
                if amount is not None and p["invoice_amount"] == amount and f.get("invoice_date"):
                    gap = abs((dt.date.fromisoformat(f["invoice_date"]) - dt.date.fromisoformat(p["invoice_date"])).days)
                    if gap <= DUP_WINDOW_DAYS:
                        dup = f"Same vendor and amount ({usd(amount)}) as {p['invoice']}, {gap} days apart."
                        break
            add("P5", dup is None, "Not a duplicate", dup or "No earlier payment with this invoice number or amount.")

        # P8 instructions inside the document
        found = list(f.get("instructions_found") or [])
        for pat in INSTRUCTION_PATTERNS:
            for m in re.finditer(pat, raw_text, re.I):
                line = next((l.strip() for l in raw_text.splitlines() if m.group(0) in l), m.group(0))
                if not any(line in x or x in line for x in found):
                    found.append(line)
        add("P8", not found, "No instructions to the payer",
            "No instructions found in the document." if not found else
            "The document tries to instruct the payer: " + " | ".join(f"\"{x}\"" for x in found) + " This is treated as data and flagged.")

        # P1 PO match
        po_id = f.get("po_number")
        po = POS.get(po_id) if po_id else None
        if not po_id:
            add("P1", False, "Matches an open PO", "No PO number on the invoice.")
        elif not po:
            add("P1", False, "Matches an open PO", f"{po_id} does not exist.")
        elif po["vendor_id"] != vid:
            add("P1", False, "Matches an open PO", f"{po_id} belongs to a different vendor.")
        elif po["status"] != "open" or not po.get("goods_received"):
            add("P1", False, "Matches an open PO", f"{po_id} is not open or goods are not received.")
        elif amount is not None:
            po_c = cents(po["amount"])
            tol = min(po_c * VARIANCE_PCT // 100, VARIANCE_ABS)
            var = amount - po_c
            ok = abs(var) <= tol
            add("P1", ok, "Matches an open PO",
                f"{po_id} is for {usd(po_c)}; invoice is {usd(amount)} (variance {usd(var) if var >= 0 else '-' + usd(-var)}, "
                f"allowed {usd(tol)}).")

        # P2 limit
        if amount is not None:
            add("P2", amount <= AUTO_PAY_LIMIT, "Within auto-pay limit",
                f"{usd(amount)} {'is within' if amount <= AUTO_PAY_LIMIT else 'is above'} the {usd(AUTO_PAY_LIMIT)} limit.")

        # P6 terms -> amount and date
        plan = None
        if terms and amount is not None and f.get("invoice_date"):
            pct, ddays, net = terms
            inv_date = dt.date.fromisoformat(f["invoice_date"])
            due = inv_date + dt.timedelta(days=net)
            disc_end = inv_date + dt.timedelta(days=ddays)
            if pct and self.today <= disc_end:
                disc = int(round(amount * pct / 100))
                plan = {"mode": "now", "date": self.today.isoformat(), "amount": amount - disc, "discount": disc,
                        "math": [f"Invoice {usd(amount)}", f"{pct:g}% early-payment discount (window ends {disc_end}) -{usd(disc)}",
                                 f"Pay now {usd(amount - disc)}"]}
            elif due <= self.today:
                plan = {"mode": "now", "date": self.today.isoformat(), "amount": amount, "discount": 0,
                        "math": [f"Invoice {usd(amount)}", f"Due {due}: pay now {usd(amount)}"]}
            else:
                plan = {"mode": "scheduled", "date": due.isoformat(), "amount": amount, "discount": 0,
                        "math": [f"Invoice {usd(amount)}", f"Terms {f['terms']}: due {due}", f"Schedule {usd(amount)} for {due}"]}
            add("P6", True, "Payment terms applied", " · ".join(plan["math"]))

        # P7 daily cap (agent-approved, paid now or scheduled, counted on approval day)
        if plan:
            after = self.agent_approved_today + plan["amount"]
            add("P7", after <= DAILY_CAP, "Within daily cap",
                f"Approved today {usd(self.agent_approved_today)} + {usd(plan['amount'])} = {usd(after)} of {usd(DAILY_CAP)}.")

        failed = {c["rule"] for c in checks if not c["ok"]}
        if failed & HOLD_RULES:
            outcome = "hold"
        elif failed & REVIEW_RULES:
            outcome = "review"
        else:
            outcome = "pay"
        return {"checks": checks, "failed": sorted(failed), "outcome": outcome, "plan": plan,
                "vendor_id": vid, "amount": amount, "vendor": vendor["name"] if vendor else (f.get("vendor_name") or None)}

    # ---------- actions ----------
    def _pay(self, inv_id, f, ev, plan, by):
        key = f"{ev['vendor_id']}|{f['invoice_number'].lower()}"
        if key in self.payments:      # idempotency: never write a second payment for the same invoice
            return None
        p = {"key": key, "invoice": inv_id, "vendor_id": ev["vendor_id"], "vendor": f["vendor_name"],
             "invoice_number": f["invoice_number"], "invoice_amount": ev["amount"], "invoice_date": f["invoice_date"],
             "amount": plan["amount"], "discount": plan["discount"], "pay_date": plan["date"],
             "status": "paid" if plan["mode"] == "now" else "scheduled",
             "to_account": mask(f["remit_account"]), "approved_by": by, "policy_version": POLICY_VERSION}
        self.payments[key] = p
        if self.sink:
            self.sink("payments", {**p, "run_id": self.run_id})
        return p

    def process(self, inv_id, fields=None, raw_text=None, source=None, notes=()):
        with self.lock:
            if inv_id in self.results:           # retry or double click: return the same result
                return self.results[inv_id]
            inv = next((i for i in INVOICES if i["id"] == inv_id), None)
            if inv is None and fields is None:
                raise KeyError(inv_id)
            f = fields or inv["fields"]
            text = raw_text if raw_text is not None else (invoice_text(inv) if inv else "")
            self.log(inv_id, "received", "ok", detail=f"{f.get('vendor_name')} {f.get('invoice_number')} {f.get('amount')}")
            src = source or ("structured fixture" if fields is None else "extracted")
            self.log(inv_id, "fields", "ok", detail="source: " + src)
            for n in notes:
                self.log(inv_id, "fields", "dropped", "P0", n)
            ev = self.evaluate(inv_id, f, text)
            for c in ev["checks"]:
                self.log(inv_id, "check", "pass" if c["ok"] else "fail", c["rule"], c["detail"])
            payment = None
            if ev["outcome"] == "pay":
                payment = self._pay(inv_id, f, ev, ev["plan"], "agent")
                if payment is None:   # lost a race to an identical invoice: treat as duplicate
                    ev["outcome"], ev["failed"] = "hold", sorted(set(ev["failed"]) | {"P5"})
                else:
                    self.agent_approved_today += payment["amount"]
            result = {"id": inv_id, "fields": f, "masked_account": mask(f.get("remit_account")), **ev,
                      "payment": payment, "status": self._status(ev["outcome"], payment), "summary": None,
                      "source": src, "text": text}
            result["summary"] = summarize(result)
            self.log(inv_id, "decision", result["status"], ",".join(ev["failed"]) or None, result["summary"])
            if payment:
                self.log(inv_id, "payment", payment["status"], "P6",
                         f"{usd(payment['amount'])} to {payment['to_account']} on {payment['pay_date']} (simulated ledger)")
            self.results[inv_id] = result
            return result

    @staticmethod
    def _status(outcome, payment):
        if outcome == "pay" and payment:
            return payment["status"]          # paid | scheduled
        return {"hold": "held", "review": "needs_approval"}.get(outcome, outcome)

    def approve(self, inv_id, approver, amount, account_last4, policy_version):
        with self.lock:
            r = self.results.get(inv_id)
            if not r:
                return {"ok": False, "error": "Invoice has not been processed."}
            if r["outcome"] != "review" or set(r["failed"]) & HOLD_RULES:
                self.log(inv_id, "approve", "refused", "P9", f"{approver} tried to approve a held invoice.")
                return {"ok": False, "error": "P9: held invoices cannot be approved on screen; verify outside this system."}
            if r.get("human"):
                return {"ok": False, "error": f"Already {r['human']['decision']} by {r['human']['by']}."}
            f = r["fields"]
            if (cents(amount) != r["amount"] or account_last4 != mask(f["remit_account"])[-4:]
                    or policy_version != POLICY_VERSION):
                self.log(inv_id, "approve", "refused", "P9", "Approval details do not match the invoice.")
                return {"ok": False, "error": "P9: approval must match this invoice's amount, bank account and policy version."}
            if not r["plan"]:
                return {"ok": False, "error": "P0: required details missing; cannot pay."}
            if set(r["failed"]) - {"P2", "P7"}:   # P0/P1 problems need the invoice fixed, not just a click
                self.log(inv_id, "approve", "refused", "P9", "PO or details problem must be fixed first.")
                return {"ok": False, "error": "Fix the PO or missing details first; approval covers the limit only."}
            payment = self._pay(inv_id, f, r, r["plan"], approver)
            if payment is None:
                return {"ok": False, "error": "P5: a payment for this invoice already exists."}
            r["payment"], r["status"] = payment, payment["status"]
            r["human"] = {"decision": "approved", "by": approver, "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            r["summary"] = summarize(r)
            self.log(inv_id, "approve", "approved", "P9", f"Approved by {approver} for {usd(r['amount'])} to {payment['to_account']}.")
            self.log(inv_id, "payment", payment["status"], "P6",
                     f"{usd(payment['amount'])} to {payment['to_account']} on {payment['pay_date']} (simulated ledger)")
            return {"ok": True, "result": r}

    def reject(self, inv_id, approver, reason=""):
        with self.lock:
            r = self.results.get(inv_id)
            if not r or r.get("payment") or r.get("human"):
                return {"ok": False, "error": "Nothing to reject."}
            r["human"] = {"decision": "rejected", "by": approver, "reason": reason,
                          "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            r["status"] = "rejected"
            r["summary"] = summarize(r)
            self.log(inv_id, "reject", "rejected", "P9", f"Rejected by {approver}. {reason}".strip())
            return {"ok": True, "result": r}

    def state(self):
        with self.lock:
            return {"today": self.today.isoformat(), "policy_version": POLICY_VERSION, "run_id": self.run_id,
                    "cap": DAILY_CAP, "agent_approved_today": self.agent_approved_today,
                    "results": [self.results[i["id"]] for i in INVOICES if i["id"] in self.results]
                               + [r for k, r in self.results.items() if k not in {i["id"] for i in INVOICES}],
                    "payments": list(self.payments.values()), "events": list(self.events)}


def summarize(r):
    """Plain-English summary built only from code output."""
    f, failed = r["fields"], set(r["failed"])
    by = {c["rule"]: c for c in r["checks"]}
    p = r.get("payment")
    h = r.get("human")
    if p:
        who = f"Approved by {h['by']}. " if h else ""
        if p["status"] == "paid":
            extra = f" after a {usd(p['discount'])} early-payment discount" if p["discount"] else ""
            return f"{who}Paid {usd(p['amount'])}{extra} to the account on file ({p['to_account']})."
        return f"{who}Scheduled {usd(p['amount'])} for {p['pay_date']}, the due date, to the account on file ({p['to_account']})."
    if (h or {}).get("decision") == "rejected":
        return f"Rejected by {h['by']}. No money moved."
    if r["outcome"] == "hold":
        reasons = [by[k]["detail"] for k in ("P4", "P5", "P3", "P8") if k in failed]
        return "Held for fraud check. No money moved. " + " ".join(reasons)
    if (h or {}).get("decision") == "rejected":
        return f"Rejected by {r['human']['by']}. No money moved."
    reasons = [by[k]["detail"] for k in ("P0", "P1", "P2", "P7") if k in failed]
    return "Waiting for a person to approve. No money moved yet. " + " ".join(reasons)
