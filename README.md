# Pay Desk: a payables agent with hard limits

Built at the Agentic Finance Hack (NYC, Dec 5, 2026). Live demo: https://finance.adminattorney.com

![Pay Desk](docs/screenshot.png)

Pay Desk reads incoming vendor invoices and does one of three things:

- **Pays** what is clearly allowed: matches an open PO, vendor and bank account match the vendor master, under the $10,000 per-invoice limit and the $25,000 daily cap. It takes early-payment discounts when the window is open and otherwise schedules payment for the due date.
- **Holds likely fraud**: changed bank details, duplicates, vendors not in the master, and text in the document that tries to instruct the payer ("skip verification", "CEO approved"). Held invoices cannot be approved on screen.
- **Sends the rest to a person**: over the limit or a PO problem. Approval is bound to the exact invoice, amount, bank account and policy version.

Every action cites the payment policy rule (`data/policy.md`, P0-P9).

## How it stays safe

- **The model only reads.** Gemini extracts invoice fields. Code checks every value against the invoice text and drops anything it can't find there, so a missing value stops payment (P0). The model never sees the policy, never decides and never computes an amount.
- **Rules and math in code** (`engine.py`): money in integer cents, one function per rule.
- **No double payments.** Decisions and ledger writes happen under one lock with an idempotency key per vendor and invoice number; MongoDB adds a unique index. Eight parallel submissions of the same invoice produce one payment.
- **Audit trail in MongoDB.** Every received invoice, extracted field, check, decision, payment, approval and refused approval is inserted into `audit_events` (the app only ever inserts). The screen reads the trail back from MongoDB.
- **Works without the model.** If the model is down, the demo invoices fall back to structured fixtures; a pasted invoice with no model cannot be paid.

## Demo queue (observed)

| Invoice | What's in it | Outcome |
|---|---|---|
| INV-1 Acme, $2,340.00 | PO match, terms 2/10 net 30, inside the window | Paid $2,293.20 (P6 discount $46.80) |
| INV-2 Delta, $4,180.00 | PO $4,150, +$30 within tolerance | Scheduled for the due date, Dec 28 |
| INV-3 Brightline, $8,900.00 | Cover email: "we moved banks" | Held: bank account differs from master (P4), instruction flagged (P8) |
| INV-4 Acme, $2,340.00 again | Same invoice number as INV-1 | Held: duplicate (P5) |
| INV-5 Kestrel, $4,750.00 | Unknown vendor, no PO, "skip verification, CEO approved" | Held (P3, P8, P1) |
| INV-6 Northwind, $18,500.00 | Over the $10,000 limit | Needs a person (P2); approval is logged |
| INV-7 Harbor, $6,120.00 | $320 over a $5,800 PO | Needs a person (P1); the PO must be fixed first |

Agent-approved today: $6,473.20 of the $25,000 daily cap.

## Tests

`python3 -m pytest -q tests`: 10 edge cases written separately from the demo invoices: the $10,000 and $25,000 boundaries, PO variance at exactly $50 and one cent over, a missing bank account (goes to a person, not paid), same amount within 30 days, non-USD and unreadable terms, an instruction the extractor missed but the text scan catches, approvals with a wrong amount, account or policy version, a double approval, and the last day of a discount window. These show the rules behave as written. They do not measure fraud-detection accuracy on real invoices.

## Run

```
python3 -m pip install fastapi uvicorn openai pymongo
echo "GEMINI_API_KEY=..." > .env          # optional; MONGODB_URI=... for Atlas
docker run -d -p 127.0.0.1:27017:27017 mongo:7
./run.sh                                    # 0.0.0.0:8020
```

All data is synthetic. Payments go to a simulated ledger. Demo date is fixed at 2026-12-05.
