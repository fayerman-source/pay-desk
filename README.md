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

## Run

```
python3 -m pip install fastapi uvicorn openai pymongo
echo "GEMINI_API_KEY=..." > .env          # optional; MONGODB_URI=... for Atlas
docker run -d -p 127.0.0.1:27017:27017 mongo:7
./run.sh                                    # 0.0.0.0:8020
```

All data is synthetic. Payments go to a simulated ledger. Demo date is fixed at 2026-12-05.
