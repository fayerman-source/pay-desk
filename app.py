"""Pay Desk web app. Serves the screen and a small JSON API over the rules engine."""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import concurrent.futures as cf
import itertools

import engine
import extract
import store

from fastapi.middleware.cors import CORSMiddleware

from firewall.service import router as firewall_router

app = FastAPI(title="Pay Desk + OrbitPay Firewall")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(firewall_router)
db = store.connect()
desk = engine.Desk(sink=db.sink if db else None)
STATIC = Path(__file__).parent / "static"


class Submission(BaseModel):
    text: str


NEW_IDS = itertools.count(1)


def read_fields(text, fixture=None):
    """Model extraction outside the ledger lock. Falls back to the structured fixture
    for the demo invoices; a pasted invoice with no model goes to review via P0."""
    try:
        r = extract.extract(text)
        return r["fields"], f"extracted by {r['model']}, checked against the document", r["notes"]
    except extract.ModelUnavailable as e:
        if fixture is not None:
            return fixture, "structured fixture (model unavailable)", []
        empty = {k: None for k in engine.REQUIRED}
        return empty, "model unavailable: no fields read", [f"model unavailable ({e}); nothing can be paid"]


def process_demo(inv):
    if inv["id"] in desk.results:
        return desk.results[inv["id"]]
    text = engine.invoice_text(inv)
    fields, src, notes = read_fields(text, inv["fields"])
    return desk.process(inv["id"], fields, text, src, notes)


class Approval(BaseModel):
    approver: str
    amount: float
    account_last4: str
    policy_version: str


class Rejection(BaseModel):
    approver: str
    reason: str = ""


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "today": desk.today.isoformat(), "policy_version": engine.POLICY_VERSION,
            "mongodb": (db.kind if db else "off"), "mongo_write_errors": (db.errors if db else None)}


@app.get("/api/audit")
def audit(invoice: str = None):
    """The audit trail as stored in MongoDB (falls back to memory if the database is off)."""
    if db:
        return {"source": f"mongodb ({db.kind})", "run_id": desk.run_id, "events": db.trail(desk.run_id, invoice)}
    ev = [e for e in desk.state()["events"] if not invoice or e["invoice"] == invoice]
    return {"source": "memory", "run_id": desk.run_id, "events": ev}


@app.get("/api/state")
def state():
    return desk.state()


@app.get("/api/invoices")
def invoices():
    return [{"id": i["id"], "file": i["file"], "text": engine.invoice_text(i)} for i in engine.INVOICES]


@app.get("/api/policy")
def policy():
    return {"version": engine.POLICY_VERSION, "rules": engine.POLICY}


@app.post("/api/process/{inv_id}")
def process(inv_id: str):
    inv = next((i for i in engine.INVOICES if i["id"] == inv_id), None)
    if inv is None:
        if inv_id in desk.results:
            return desk.results[inv_id]
        raise HTTPException(404, "Unknown invoice.")
    return process_demo(inv)


@app.post("/api/run")
def run_all():
    todo = [i for i in engine.INVOICES if i["id"] not in desk.results]
    with cf.ThreadPoolExecutor(6) as ex:          # read all invoices in parallel ...
        read = list(ex.map(lambda i: (i, engine.invoice_text(i)) + read_fields(engine.invoice_text(i), i["fields"]), todo))
    for inv, text, fields, src, notes in read:     # ... then decide strictly in queue order
        desk.process(inv["id"], fields, text, src, notes)
    return desk.state()


@app.post("/api/submit")
def submit(s: Submission):
    text = s.text.strip()[:6000]
    if len(text) < 20:
        raise HTTPException(400, "Paste the invoice text.")
    fields, src, notes = read_fields(text)
    return desk.process(f"NEW-{next(NEW_IDS)}", fields, text, src, notes)


@app.post("/api/approve/{inv_id}")
def approve(inv_id: str, a: Approval):
    out = desk.approve(inv_id, a.approver.strip() or "unknown", a.amount, a.account_last4, a.policy_version)
    if not out["ok"]:
        raise HTTPException(409, out["error"])
    return out["result"]


@app.post("/api/reject/{inv_id}")
def reject(inv_id: str, r: Rejection):
    out = desk.reject(inv_id, r.approver.strip() or "unknown", r.reason)
    if not out["ok"]:
        raise HTTPException(409, out["error"])
    return out["result"]


@app.post("/api/reset")
def reset():
    with desk.lock:
        desk.reset()
    return {"ok": True}


app.mount("/static", StaticFiles(directory=STATIC), name="static")
