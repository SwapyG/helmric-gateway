"""The gateway server — an OpenAI-compatible endpoint with verified routing inside.

Integration is one line: point your OpenAI SDK's base_url at this server. Declare
the workflow per request via the `helmric` extension field (OpenAI SDKs pass it
through with extra_body):

    client.chat.completions.create(
        model="gpt-5.5",
        messages=[...],
        extra_body={"helmric": {
            "workflow": "grounded",              # grounded | coding | reasoning
            "sources": [{"id": "policy", "text": "..."}],   # grounded ground truth
            # "tests": "assert f(2)==4",         # coding ground truth
            # "mode": "shadow",                  # override the server default
        }},
    )

Modes:
  live   — verified routing serves the request: local first, verify, escalate on
           failure. Savings are real and ledgered per request.
  shadow — your frontier serves the request UNTOUCHED; the local+verify path runs
           in the background and the ledger records what it would have done.
           Zero-risk audit data for the savings report.

Undeclared workflow = "reasoning" = honest passthrough to the frontier. The gateway
never routes to a cheap model without a verifier standing behind it.
"""
from __future__ import annotations

import os
import time
import uuid
from typing import Any, Optional

import hmac
import secrets

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

from . import ledger, report, signing
from .chassis import Helmric
from .engines import ApiEngine, LocalEngine
from .workflows import KNOWN, build_workflows

LOCAL_MODEL = os.environ.get("HELMRIC_LOCAL_MODEL", "qwen2.5:7b")
CODE_MODEL = os.environ.get("HELMRIC_CODE_MODEL", "")          # optional code-capable local
FRONTIER_MODEL = os.environ.get("HELMRIC_FRONTIER_MODEL", "gpt-5.5")
# any OpenAI-compatible provider (OpenAI default; DeepSeek, Azure, a test double…)
FRONTIER_BASE_URL = os.environ.get("HELMRIC_FRONTIER_BASE_URL") or None
DEFAULT_MODE = os.environ.get("HELMRIC_MODE", "live")          # live | shadow

app = FastAPI(title="Helmric Gateway", version="0.1.0")

_state: dict[str, Any] = {}

# ── auth: secure by default. A stranger's box must never run open. If no token
# is configured, one is GENERATED at startup and printed once — there is no
# unauthenticated mode. /helmric/ping (liveness) and /helmric/pubkey (a public
# key is public by nature) are the only open routes.
API_TOKEN = os.environ.get("HELMRIC_API_TOKEN") or secrets.token_urlsafe(24)
if not os.environ.get("HELMRIC_API_TOKEN"):
    print(f"HELMRIC_API_TOKEN={API_TOKEN}   (generated — set it in the env to pin it)")


def _require_token(request: Request) -> None:
    """Bearer header for SDK clients; ?token= for the browser (a page's fetch
    inherits the token from its own URL — same pattern as the review-queue SSE)."""
    auth = request.headers.get("authorization", "")
    supplied = auth[7:] if auth.lower().startswith("bearer ") else \
        request.query_params.get("token", "")
    if not hmac.compare_digest(supplied, API_TOKEN):
        raise HTTPException(status_code=401, detail="missing or invalid token")


@app.on_event("startup")
def _startup() -> None:
    local = LocalEngine(LOCAL_MODEL)
    frontier = ApiEngine(FRONTIER_MODEL, tier="frontier", base_url=FRONTIER_BASE_URL)
    code_local = LocalEngine(CODE_MODEL) if CODE_MODEL else None
    workflows = build_workflows(local, frontier, code_local_engine=code_local)
    _state["chassis"] = Helmric(workflows, frontier_engine_for_baseline=frontier)
    _state["frontier"] = frontier
    _state["local"] = local
    _state["workflows"] = workflows


class ChatMessage(BaseModel):
    role: str
    content: Any = ""


class HelmricExt(BaseModel):
    workflow: str = "reasoning"
    sources: Optional[list] = None
    tests: Optional[str] = None
    mode: Optional[str] = None


class ChatRequest(BaseModel):
    model: str
    messages: list[ChatMessage]
    stream: bool = False
    helmric: Optional[HelmricExt] = None

    class Config:
        extra = "allow"     # tolerate any other OpenAI params


def _split_messages(messages: list[ChatMessage]) -> tuple[str, str]:
    """system = joined system messages; prompt = the conversation transcript."""
    system_parts, convo = [], []
    for m in messages:
        content = m.content if isinstance(m.content, str) else str(m.content)
        if m.role == "system":
            system_parts.append(content)
        else:
            convo.append(content if m.role == "user" else f"[assistant]: {content}")
    return "\n\n".join(system_parts), "\n\n".join(convo)


def _openai_response(content: str, model: str, tokens_in: int, tokens_out: int,
                     helmric_block: dict) -> dict:
    return {
        "id": f"helmric-{uuid.uuid4().hex[:20]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out,
                  "total_tokens": tokens_in + tokens_out},
        "helmric": helmric_block,
    }


# ── shadow workers: SAMPLED, BOUNDED — an audit needs a fair sample, not 100%
# coverage, and the compare backlog must never grow without limit. Every shadow
# request is still ledgered (spend totals stay true); only the sampled fraction
# gets the local+verify comparison. Skips are recorded as skips, never hidden.
SHADOW_SAMPLE = max(0.0, min(1.0, float(os.environ.get("HELMRIC_SHADOW_SAMPLE", "1.0"))))
SHADOW_QUEUE_MAX = int(os.environ.get("HELMRIC_SHADOW_QUEUE", "50"))

import queue as _queue
import random as _random
import threading as _threading

_shadow_q: "_queue.Queue[tuple]" = _queue.Queue(maxsize=SHADOW_QUEUE_MAX)


def _record_shadow_row(workflow, model_requested, prompt, frontier_cost,
                       tokens_in, tokens_out, frontier_output,
                       local_pass, evidence, verifier_name) -> None:
    sig = signing.sign_record({
        "ts": round(time.time(), 3), "mode": "shadow", "workflow": workflow,
        "local_pass": local_pass, "frontier_cost": round(frontier_cost, 6),
    })
    ledger.record_shadow(
        workflow=workflow, model_requested=model_requested, prompt=prompt,
        frontier_cost=frontier_cost, tokens_in=tokens_in, tokens_out=tokens_out,
        frontier_output=frontier_output, local_pass=local_pass,
        evidence=evidence, verifier=verifier_name, signature=sig,
    )


def _shadow_worker() -> None:
    while True:
        job = _shadow_q.get()
        workflow, system, prompt, signal, model_requested, cost, tin, tout, out = job
        local_pass: Optional[bool] = None
        evidence, verifier_name = "", ""
        try:
            wf = _state["workflows"].get(workflow)
            if wf is None or workflow == "reasoning":
                # honest row, not an empty one: this traffic class has no verifier,
                # so no comparison is possible and no saving is ever claimed for it.
                evidence = "not comparable (no verifier for this workflow)"
            else:
                # the comparison must measure the path that would actually run,
                # so the local-tier discipline applies here too
                suffix = getattr(wf, "local_system_suffix", "") or ""
                gen = wf.engine_tiers[0].generate(system + suffix, prompt)
                verdict = wf.verifier.check(gen.text, signal)
                if verdict.checkable:
                    local_pass = bool(verdict.verified)
                    evidence, verifier_name = verdict.evidence, verdict.verifier_name
        except Exception as exc:  # noqa: BLE001 — a failed compare is data, not an outage
            evidence = f"shadow compare failed: {exc}"[:200]
        _record_shadow_row(workflow, model_requested, prompt, cost, tin, tout, out,
                           local_pass, evidence, verifier_name)
        _shadow_q.task_done()


_threading.Thread(target=_shadow_worker, daemon=True, name="helmric-shadow").start()


def _shadow_submit(workflow: str, system: str, prompt: str, signal,
                   model_requested: str, frontier_cost: float,
                   tokens_in: int, tokens_out: int, frontier_output: str) -> None:
    """Ledger every shadow request; enqueue the compare only for the sampled
    fraction, and only while the queue has room. Skips are honest rows."""
    if _random.random() >= SHADOW_SAMPLE:
        _record_shadow_row(workflow, model_requested, prompt, frontier_cost,
                           tokens_in, tokens_out, frontier_output,
                           None, f"not compared (sampled out, rate={SHADOW_SAMPLE})", "")
        return
    try:
        _shadow_q.put_nowait((workflow, system, prompt, signal, model_requested,
                              frontier_cost, tokens_in, tokens_out, frontier_output))
    except _queue.Full:
        _record_shadow_row(workflow, model_requested, prompt, frontier_cost,
                           tokens_in, tokens_out, frontier_output,
                           None, f"not compared (backlog full at {SHADOW_QUEUE_MAX})", "")


@app.post("/v1/chat/completions", dependencies=[Depends(_require_token)])
def chat_completions(req: ChatRequest, background: BackgroundTasks):
    if req.stream:
        return JSONResponse(status_code=400, content={"error": {
            "message": "streaming is not supported yet; verification needs the full "
                       "output before it can stand behind it. Set stream=false.",
            "type": "invalid_request_error"}})

    ext = req.helmric or HelmricExt()
    workflow = ext.workflow if ext.workflow in KNOWN else "reasoning"
    mode = (ext.mode or DEFAULT_MODE).lower()
    signal = ext.tests if workflow == "coding" else ext.sources
    system, prompt = _split_messages(req.messages)

    if mode == "shadow":
        # serve from THEIR frontier untouched; compare (sampled, bounded) off-path
        gen = _state["frontier"].generate(system, prompt)
        background.add_task(_shadow_submit, workflow, system, prompt, signal,
                            req.model, gen.cost_usd, gen.tokens_in, gen.tokens_out, gen.text)
        return _openai_response(gen.text, gen.engine_name, gen.tokens_in, gen.tokens_out, {
            "mode": "shadow", "workflow": workflow,
            "note": "served untouched by the frontier; local+verify comparison ledgered",
        })

    result = _state["chassis"].run(workflow, system, prompt, ground_truth_signal=signal)
    ledger.record_live(result, req.model, prompt)
    v = result.verdict
    return _openai_response(result.output, result.answered_by,
                            result.tokens_in, result.tokens_out, {
        "mode": "live", "workflow": workflow,
        "verified": v.verified if v.checkable else None,
        "checkable": v.checkable,
        "escalated": result.escalated,
        "served_by": result.answered_by,
        "cost_usd": result.cost_usd,
        "baseline_usd": result.cost_if_all_frontier,
        "saved_usd": round(max(result.cost_if_all_frontier - result.cost_usd, 0.0), 6),
        "evidence": v.evidence,
        "signature": result.signature,
        "pubkey": signing.public_key_hex(),
    })


@app.get("/v1/models", dependencies=[Depends(_require_token)])
def models():
    data = [{"id": m, "object": "model", "owned_by": "helmric-gateway"}
            for m in {LOCAL_MODEL, FRONTIER_MODEL} if m]
    return {"object": "list", "data": data}


@app.get("/helmric/report", dependencies=[Depends(_require_token)])
def report_json(days: float = 30.0):
    return ledger.rollup(since_ts=time.time() - days * 86400)


@app.get("/helmric/report.md", dependencies=[Depends(_require_token)])
def report_md(days: float = 30.0):
    roll = ledger.rollup(since_ts=time.time() - days * 86400)
    return PlainTextResponse(report.render_markdown(roll, days=days))


@app.get("/helmric/pubkey")
def pubkey():
    return {"algorithm": "Ed25519", "public_key": signing.public_key_hex()}


@app.get("/helmric/dashboard", dependencies=[Depends(_require_token)])
def dashboard():
    """The report as a page — self-contained, served from this box, no CDNs.
    Works on an air-gapped customer machine; reads /helmric/report on same host."""
    from fastapi.responses import HTMLResponse
    path = os.path.join(os.path.dirname(__file__), "dashboard.html")
    with open(path, encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/helmric/ping")
def ping():
    return {"ok": True}


@app.get("/helmric/health", dependencies=[Depends(_require_token)])
def health():
    return {"ok": True, "mode": DEFAULT_MODE, "local": LOCAL_MODEL,
            "frontier": FRONTIER_MODEL, "workflows": KNOWN,
            "shadow_sample": SHADOW_SAMPLE, "shadow_queue_depth": _shadow_q.qsize(),
            "local_concurrency": os.environ.get("HELMRIC_LOCAL_CONCURRENCY", "2")}
