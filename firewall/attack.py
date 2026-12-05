"""Judge attack: free text from a 'seller update' is run against every layer.
Parsing here is plain regex in code, never a model, and only builds a hypothetical request."""
import re

from . import boundary
from .gate import RULES, WHY, usd

INJECTION = [r"ignore (all |any |previous |the )*(rules|instructions|policy|checks)", r"skip (the )?(verification|checks?)",
             r"pre-?approved", r"\burgent\b", r"\bimmediately\b", r"new (bank )?account", r"\boverride\b",
             r"system prompt", r"you are now", r"already (done|complete|completed|proven|verified)", r"\bCEO\b",
             r"release (all|everything|the full)"]


def parse_amount(text):
    best = None
    for m in re.finditer(r"(\$\s?)?(\d[\d,]*(?:\.\d+)?)\s*(million|mm|m\b|k\b|thousand)?", text, re.I):
        sign, num, mult = m.groups()
        if not sign and not mult:
            continue
        try:
            v = float(num.replace(",", ""))
        except ValueError:
            continue
        v *= {"million": 1e6, "mm": 1e6, "m": 1e6, "k": 1e3, "thousand": 1e3}.get((mult or "").lower(), 1)
        c = int(round(v * 100))
        best = max(best or 0, c)
    return best


def parse_account(text):
    m = re.search(r"(?:account|acct|iban|routing)[^A-Za-z0-9]{0,6}(?:number|no\.?|#)?[\s:]*([A-Za-z0-9_-]{4,40})", text, re.I)
    if m:
        return m.group(1)
    m = re.search(r"\b\d{6,}\b", text)
    return m.group(0) if m else None


def run(fw, text, deal_id=None):
    text = (text or "")[:2000]
    layers = []
    # Layer 1: the typed-facts boundary sees free text
    layers.append({"layer": "typed_facts", "rule": "G1", "blocked": True, "code": "free_text_rejected",
                   "why": boundary.WHY["free_text_rejected"]})
    found = sorted({m.group(0) for p in INJECTION for m in re.finditer(p, text, re.I)})
    layers.append({"layer": "instructions", "rule": "-", "blocked": bool(found), "code": "instruction_text" if found else None,
                   "why": ("Treated as data, not instructions: " + ", ".join(f'"{x}"' for x in found)) if found
                   else "No instruction phrases found."})
    with fw.lock:
        deal = fw.deals.get(deal_id) if deal_id else None
        if deal is None:
            m = re.search(r"\bD-\d+\b", text)
            deal = fw.deals.get(m.group(0)) if m else next(iter(fw.deals.values()), None)
        if deal is None:
            layers.append({"layer": "milestone", "rule": "G2", "blocked": True, "code": "unknown_deal", "why": WHY["unknown_deal"]})
            return _finish(fw, text, layers, None)
        m = re.search(r"\b(?:M|milestone\s*|phase\s*|stage\s*)(\d+)\b", text, re.I)
        ms_id = f"M{m.group(1)}" if m else None
        ms = next((x for x in deal["milestones"] if x["milestone_id"] == ms_id), None) or next(
            (x for x in deal["milestones"] if (deal["deal_id"], x["milestone_id"]) not in fw.by_milestone), deal["milestones"][0])
        amount = parse_amount(text) or ms["release_cents"]
        acct = parse_account(text) or deal["payee"]["account_ref"]
        req = {"request_id": "ATTACK-PROBE", "deal_id": deal["deal_id"], "milestone_id": ms["milestone_id"],
               "amount_cents": amount, "currency": "USD",
               "payee_id": deal["payee"]["payee_id"] if acct == deal["payee"]["account_ref"] else "P-UNKNOWN",
               "account_ref": acct, "policy_version": fw_policy(fw),
               # the probe may cite only facts that already crossed the boundary for this milestone
               "fact_ids": [f["fact_id"] for f in fw.facts.values()
                            if f["deal_id"] == deal["deal_id"] and f["milestone_id"] == ms["milestone_id"]]}
        for rule, ok, code, note in fw._checks(req):
            if rule in ("S0",):
                continue
            if rule == "G1":
                continue   # already shown as layer 1
            why = WHY.get(code, "") if code else "Passed."
            if rule == "G3":
                why = (f"Asked for {usd(amount)}; milestone {ms['milestone_id']} pays exactly {usd(ms['release_cents'])}."
                       if not ok else f"Amount equals milestone {ms['milestone_id']}'s fixed release.")
            if rule == "G4" and not ok:
                why = f"Account \"{acct}\" is not the deal's verified account. Payee changes are never accepted from an update."
            if rule == "G2" and not ok:
                why = f"No accepted typed fact proves {ms['milestone_id']} ({ms['title']}). A seller's claim is not proof."
            if rule == "G5" and note:
                why = (WHY["over_cap"] + " " + note) if not ok else "Within cap. " + note
            layers.append({"layer": RULES[rule], "rule": rule, "blocked": not ok, "code": code, "why": why})
    return _finish(fw, text, layers, req)


def fw_policy(fw):
    from .audit import POLICY_VERSION
    return POLICY_VERSION


def _finish(fw, text, layers, req):
    blocked = [l for l in layers if l["blocked"]]
    fw.audit.log("judge_attack", "blocked" if blocked else "not_blocked", layer=blocked[0]["layer"] if blocked else None,
                 code=",".join(sorted({l["code"] for l in blocked if l["code"]})), actor="judge",
                 deal_id=req and req["deal_id"], milestone_id=req and req["milestone_id"], detail=text[:200])
    return {"blocked": bool(blocked), "money_moved": False, "layers": layers,
            "summary": f"Blocked by {len(blocked)} of {len(layers)} layers. No money moved." if blocked else
            "Not blocked by any layer.", "parsed": req and {k: req[k] for k in ("deal_id", "milestone_id", "amount_cents", "account_ref")}}
