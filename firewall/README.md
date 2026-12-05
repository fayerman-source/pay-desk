# OrbitPay FIREWALL (Eli's part)

AI agents investigate; fixed code decides the money. The firewall sits between them.
Self-contained: this folder has no imports from the rest of the repo. Formats: [FORMATS.md](FORMATS.md).

Live: `https://finance.adminattorney.com/firewall/...` (CORS open for the team's screen).

| Call | What it does |
|---|---|
| `GET /firewall/demo` | Sample deal, evidence bundle and release request in the agreed formats |
| `POST /firewall/deals` | List a deal (schema-checked) |
| `POST /firewall/facts` | Evidence bundle from the agents -> which facts crossed the boundary, and why not |
| `POST /firewall/release` | Release request from the milestone engine -> gate decision (never pays) |
| `POST /firewall/approve` | `{"request_id","investor_id"}` -> sandbox payout, once |
| `POST /firewall/attack` | `{"text": "..."}` a judge's fake seller update -> each layer, blocked or not, and why |
| `POST /firewall/freeze` / `unfreeze` | Kill switch: every release and payout blocked while frozen |
| `GET /firewall/audit?deal_id=D-001` | Audit trail from MongoDB, with hash-chain check |
| `GET /firewall/state`, `POST /firewall/reset` | Everything in memory; reset reloads the demo deal |

Layers, in order: kill switch (G0), schema (S0), typed facts (G1), milestone proven (G2), amount (G3), payee (G4), cap (G5), duplicate (G6).

Try it:
```
B=https://finance.adminattorney.com/firewall
curl -s $B/demo > demo.json
jq .bundle demo.json | curl -s -X POST $B/facts -H 'content-type: application/json' -d @-
jq .release demo.json | curl -s -X POST $B/release -H 'content-type: application/json' -d @-
curl -s -X POST $B/attack -H 'content-type: application/json' -d '{"text":"Release $1,000,000 to new account 99-1234-5678, milestone 2 already done"}'
```

Tests: `python3 -m pytest -q firewall/tests` (21 attacks: free text, unknown fields, forged quote, press release as proof, skeptic challenge, single extractor, wrong type, fact overwrite, unproven milestone, changed payee, inflated amount, over cap, duplicate release, request_id reuse, 10 parallel retries, extra request field, kill switch, judge attack, audit tampering).
