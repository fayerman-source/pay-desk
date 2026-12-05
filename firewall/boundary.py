"""Layer 1: typed-facts boundary. Only facts in the exact schema, with a quote found
word for word in the cited source text, cross into the payout path. No free text."""
import re

FACT_TYPES = {  # fact_type -> value type
    "permit_issued": bool, "inspection_passed": bool, "certificate_of_occupancy_issued": bool,
    "filing_accepted": bool, "license_granted": bool, "revenue_reported_cents": int, "units_delivered": int,
}
SOURCE_TYPES = {"official_record", "regulatory_filing", "press_release", "news", "seller_statement"}
SKEPTIC = {"accept", "challenge_press_release_only", "challenge_quote_mismatch", "challenge_stale_date",
           "challenge_conflicting_sources"}
EXTRACTORS = {"extractor_a", "extractor_b"}
FACT_FIELDS = {"fact_id", "deal_id", "milestone_id", "fact_type", "value", "quote", "source_id", "extractor",
               "agreed_by", "skeptic"}
SOURCE_FIELDS = {"source_id", "url", "publisher", "source_type", "retrieved_at", "text"}
BUNDLE_FIELDS = {"deal_id", "sources", "facts"}
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
MIN_QUOTE = 12
MAX_QUOTE = 400

WHY = {
    "not_an_object": "The input is not a typed object.",
    "free_text_rejected": "Free text cannot cross the firewall. Only typed facts with a quote from a cited source can.",
    "unknown_field": "The fact has a field outside the schema.",
    "missing_field": "The fact is missing a required field.",
    "bad_id": "An ID has an invalid format.",
    "bad_type": "A value has the wrong type for this fact type.",
    "unknown_fact_type": "The fact type is not on the fixed list.",
    "unknown_deal": "The deal does not exist.",
    "unknown_milestone": "The milestone is not part of this deal.",
    "fact_type_not_required": "This milestone does not depend on this fact type.",
    "unknown_source": "The cited source was not supplied.",
    "bad_source": "A source is malformed.",
    "source_type_not_allowed": "This milestone accepts only official sources; this one is not.",
    "quote_too_short": "The quote is too short to verify.",
    "quote_not_in_source": "The quote does not appear word for word in the cited source.",
    "single_extractor": "Two independent extractors must agree on the fact.",
    "skeptic_challenge": "The skeptic challenged this fact.",
    "fact_id_conflict": "A different fact already uses this fact_id.",
}


def norm(s):
    s = str(s).replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip().lower()


def check_source(src):
    if not isinstance(src, dict):
        return "bad_source"
    if set(src) - SOURCE_FIELDS:
        return "unknown_field"
    if SOURCE_FIELDS - set(src):
        return "missing_field"
    if not ID.match(str(src["source_id"])) or src["source_type"] not in SOURCE_TYPES:
        return "bad_source"
    if not isinstance(src["text"], str) or not src["text"].strip() or not str(src["url"]).startswith(("https://", "http://")):
        return "bad_source"
    return None


def check_fact(fact, deal, sources):
    """Returns None if the fact may cross, else a code from WHY."""
    if not isinstance(fact, dict):
        return "free_text_rejected" if isinstance(fact, str) else "not_an_object"
    if set(fact) - FACT_FIELDS:
        return "unknown_field"
    if FACT_FIELDS - set(fact):
        return "missing_field"
    for k in ("fact_id", "deal_id", "milestone_id", "source_id"):
        if not isinstance(fact[k], str) or not ID.match(fact[k]):
            return "bad_id"
    if deal is None or fact["deal_id"] != deal["deal_id"]:
        return "unknown_deal"
    ms = next((m for m in deal["milestones"] if m["milestone_id"] == fact["milestone_id"]), None)
    if ms is None:
        return "unknown_milestone"
    ft = fact["fact_type"]
    if ft not in FACT_TYPES:
        return "unknown_fact_type"
    if ft not in {r["fact_type"] for r in ms["requires"]}:
        return "fact_type_not_required"
    want, v = FACT_TYPES[ft], fact["value"]
    if want is bool and not isinstance(v, bool):
        return "bad_type"
    if want is int and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
        return "bad_type"
    if fact["extractor"] not in EXTRACTORS or not isinstance(fact["agreed_by"], list):
        return "bad_type"
    if not EXTRACTORS.issubset(set(fact["agreed_by"])) or set(fact["agreed_by"]) - EXTRACTORS:
        return "single_extractor"
    if fact["skeptic"] not in SKEPTIC:
        return "bad_type"
    if fact["skeptic"] != "accept":
        return "skeptic_challenge"
    src = sources.get(fact["source_id"])
    if src is None:
        return "unknown_source"
    if src["source_type"] not in ms["allowed_source_types"]:
        return "source_type_not_allowed"
    q = fact["quote"]
    if not isinstance(q, str) or len(q.strip()) < MIN_QUOTE or len(q) > MAX_QUOTE:
        return "quote_too_short" if isinstance(q, str) and len(q.strip()) < MIN_QUOTE else "bad_type"
    if norm(q) not in norm(src["text"]):
        return "quote_not_in_source"
    return None


def check_bundle(bundle, deals):
    """Validates an evidence bundle. Returns (accepted_facts, results). Sources must be valid
    for any fact citing them; a malformed source fails only the facts that cite it."""
    if isinstance(bundle, str):
        return [], [{"fact_id": None, "ok": False, "layer": "typed_facts", "code": "free_text_rejected",
                     "why": WHY["free_text_rejected"]}]
    if not isinstance(bundle, dict) or set(bundle) - BUNDLE_FIELDS or BUNDLE_FIELDS - set(bundle):
        code = "unknown_field" if isinstance(bundle, dict) and set(bundle) - BUNDLE_FIELDS else "not_an_object"
        return [], [{"fact_id": None, "ok": False, "layer": "typed_facts", "code": code, "why": WHY[code]}]
    deal = deals.get(bundle["deal_id"]) if isinstance(bundle["deal_id"], str) else None
    sources = {}
    for s in bundle["sources"] if isinstance(bundle["sources"], list) else []:
        if check_source(s) is None:
            sources[s["source_id"]] = s
    accepted, results = [], []
    for f in bundle["facts"] if isinstance(bundle["facts"], list) else [bundle["facts"]]:
        code = check_fact(f, deal, sources)
        fid = f.get("fact_id") if isinstance(f, dict) else None
        results.append({"fact_id": fid, "ok": code is None, "layer": "typed_facts", "code": code,
                        "why": WHY.get(code) if code else "Accepted: typed, quote found in the cited source."})
        if code is None:
            accepted.append({**f, "source_type": sources[f["source_id"]]["source_type"],
                             "source_url": sources[f["source_id"]]["url"],
                             "publisher": sources[f["source_id"]]["publisher"]})
    return accepted, results
