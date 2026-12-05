"""Pay Desk web app. Serves the screen and a small JSON API over the rules engine."""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import engine

app = FastAPI(title="Pay Desk")
desk = engine.Desk()
STATIC = Path(__file__).parent / "static"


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
    return {"ok": True, "today": desk.today.isoformat(), "policy_version": engine.POLICY_VERSION}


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
    try:
        return desk.process(inv_id)
    except KeyError:
        raise HTTPException(404, "Unknown invoice.")


@app.post("/api/run")
def run_all():
    for i in engine.INVOICES:
        desk.process(i["id"])
    return desk.state()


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
