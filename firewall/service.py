"""OrbitPay FIREWALL HTTP service. Mount `router` in any FastAPI app, or run `app` alone:
    uvicorn firewall.service:app --host 0.0.0.0 --port 8020
"""
import json
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Body, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from . import attack as attack_mod
from .audit import Audit
from .gate import Firewall

DEMO = json.loads((Path(__file__).parent / "data" / "demo.json").read_text())
fw = Firewall(Audit())
router = APIRouter(prefix="/firewall", tags=["firewall"])


def load_demo():
    fw.add_deal(DEMO["deal"], actor="seller")


load_demo()


class Attack(BaseModel):
    text: str
    deal_id: Optional[str] = None


class Approve(BaseModel):
    request_id: str
    investor_id: str


class Freeze(BaseModel):
    by: str = "operator"
    reason_code: str = "incident"


@router.get("/health")
def health():
    s = fw.state()
    return {"ok": True, "frozen": s["frozen"], "audit_store": s["audit"]["store"], "chain_ok": s["audit"]["chain_ok"]}


@router.get("/state")
def state():
    return fw.state()


@router.post("/deals")
def add_deal(deal: Any = Body(...)):
    r = fw.add_deal(deal)
    if not r["ok"]:
        raise HTTPException(422, r["error"])
    return r


@router.post("/facts")
def facts(bundle: Any = Body(...)):
    """Evidence bundle from the agents. Returns which facts crossed the boundary and why not."""
    return fw.submit_facts(bundle)


@router.post("/release")
def release(req: Any = Body(...)):
    """Release request from the milestone engine. Returns the gate decision (never pays)."""
    return fw.release(req)


@router.post("/approve")
def approve(a: Approve):
    r = fw.approve(a.request_id, a.investor_id)
    if not r["ok"]:
        raise HTTPException(409, r["error"])
    return r


@router.post("/attack")
def attack(a: Attack):
    return attack_mod.run(fw, a.text, a.deal_id)


@router.post("/freeze")
def freeze(f: Freeze = Freeze()):
    return fw.freeze(f.by, f.reason_code)


@router.post("/unfreeze")
def unfreeze(f: Freeze = Freeze()):
    return fw.unfreeze(f.by)


@router.get("/audit")
def audit(deal_id: Optional[str] = None):
    ok, bad = fw.audit.verify()
    return {"store": fw.audit.kind, "chain_ok": ok, "first_bad_seq": bad, "events": fw.audit.read(deal_id)}


@router.get("/demo")
def demo():
    """Sample deal, evidence bundle and release request in the agreed formats."""
    return DEMO


@router.post("/reset")
def reset():
    with fw.lock:
        fw.reset()
    load_demo()
    return {"ok": True}


app = FastAPI(title="OrbitPay Firewall")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(router)
