"""The run ledger — every request's cost, verification and signature, persisted.

This is the evidence layer the product actually sells: the weekly report is a
rollup of these rows. SQLite on purpose: it lives on the customer's box, needs
no infrastructure, and an auditor can take the file.

Two row modes:
  live   — the gateway served this request (local-first, verified, escalated).
  shadow — the customer's frontier served it untouched; we recorded what the
           local+verify path WOULD have done. Zero-risk audit data.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from typing import Any, Optional

from .contracts import RunResult

_DB_PATH = os.environ.get("HELMRIC_DB", os.path.expanduser("~/.helmric-gateway/ledger.db"))
_lock = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    mode TEXT NOT NULL,                -- live | shadow
    workflow TEXT NOT NULL,
    model_requested TEXT,              -- what the client asked for
    served_by TEXT,                    -- engine that produced the shipped answer
    tier TEXT,                         -- local | frontier
    tokens_in INTEGER DEFAULT 0,
    tokens_out INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0,           -- what this request actually cost
    baseline_usd REAL DEFAULT 0,       -- estimated all-frontier cost (live mode)
    verified INTEGER,                  -- 1/0; NULL when not checkable
    checkable INTEGER DEFAULT 1,
    escalated INTEGER DEFAULT 0,
    verifier TEXT,
    evidence TEXT,
    signature TEXT,
    prompt_sha TEXT,
    output_sha TEXT,
    -- shadow-mode fields: what the local path would have done
    shadow_local_pass INTEGER,         -- 1 = local answer passed verification
    shadow_saving_usd REAL             -- the frontier spend that was avoidable
);
CREATE INDEX IF NOT EXISTS ix_runs_ts ON runs(ts);
CREATE INDEX IF NOT EXISTS ix_runs_mode ON runs(mode);
"""


def _conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(_DB_PATH), exist_ok=True)
    c = sqlite3.connect(_DB_PATH)
    c.executescript(_SCHEMA)
    return c


def _sha(s: str) -> str:
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()[:16]


def record_live(result: RunResult, model_requested: str, prompt: str) -> None:
    v = result.verdict
    # tier of the generation that actually shipped — NEVER derived from `escalated`
    # (a reasoning passthrough is frontier-served without escalating; deriving from
    # escalated would count it as local and flatter the report).
    tier = result.trace[-1]["tier"] if result.trace else "frontier"
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO runs (ts, mode, workflow, model_requested, served_by, tier, "
            "tokens_in, tokens_out, cost_usd, baseline_usd, verified, checkable, "
            "escalated, verifier, evidence, signature, prompt_sha, output_sha) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), "live", result.workflow, model_requested, result.answered_by,
             tier,
             result.tokens_in, result.tokens_out,
             result.cost_usd, result.cost_if_all_frontier,
             (int(v.verified) if v.checkable else None), int(v.checkable),
             int(result.escalated), v.verifier_name, v.evidence[:300],
             result.signature or "", _sha(prompt), _sha(result.output)),
        )


def record_shadow(*, workflow: str, model_requested: str, prompt: str,
                  frontier_cost: float, tokens_in: int, tokens_out: int,
                  frontier_output: str, local_pass: Optional[bool],
                  evidence: str, verifier: str, signature: str) -> None:
    """The customer's frontier answered (untouched). local_pass records whether the
    local candidate passed verification — i.e. whether this spend was avoidable."""
    saving = frontier_cost if local_pass else 0.0
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO runs (ts, mode, workflow, model_requested, served_by, tier, "
            "tokens_in, tokens_out, cost_usd, baseline_usd, verified, checkable, "
            "escalated, verifier, evidence, signature, prompt_sha, output_sha, "
            "shadow_local_pass, shadow_saving_usd) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), "shadow", workflow, model_requested, model_requested, "frontier",
             tokens_in, tokens_out, frontier_cost, frontier_cost,
             None, 1, 0, verifier, evidence[:300], signature,
             _sha(prompt), _sha(frontier_output),
             (None if local_pass is None else int(local_pass)), saving),
        )


def rollup(since_ts: float = 0.0) -> dict[str, Any]:
    """Aggregate the ledger into the numbers the report prints."""
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        live = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) cost, "
            "COALESCE(SUM(baseline_usd),0) baseline, "
            "SUM(escalated) escalations, "
            "SUM(CASE WHEN tier='local' THEN 1 ELSE 0 END) served_local, "
            "SUM(CASE WHEN checkable=1 THEN 1 ELSE 0 END) checkable_n, "
            "SUM(CASE WHEN verified=1 THEN 1 ELSE 0 END) verified_n "
            "FROM runs WHERE mode='live' AND ts>=?", (since_ts,)).fetchone()
        by_wf = c.execute(
            "SELECT workflow, COUNT(*) n, COALESCE(SUM(cost_usd),0) cost, "
            "COALESCE(SUM(baseline_usd),0) baseline, SUM(escalated) esc "
            "FROM runs WHERE mode='live' AND ts>=? GROUP BY workflow", (since_ts,)).fetchall()
        shadow = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) spend, "
            "SUM(CASE WHEN shadow_local_pass=1 THEN 1 ELSE 0 END) local_pass_n, "
            "SUM(CASE WHEN shadow_local_pass IS NOT NULL THEN 1 ELSE 0 END) compared_n, "
            "COALESCE(SUM(shadow_saving_usd),0) avoidable "
            "FROM runs WHERE mode='shadow' AND ts>=?", (since_ts,)).fetchone()
        escalations = c.execute(
            "SELECT evidence, COUNT(*) n FROM runs "
            "WHERE mode='live' AND escalated=1 AND ts>=? "
            "GROUP BY evidence ORDER BY n DESC LIMIT 10", (since_ts,)).fetchall()
    return {
        "live": dict(live) if live else {},
        "by_workflow": [dict(r) for r in by_wf],
        "shadow": dict(shadow) if shadow else {},
        "top_escalations": [dict(r) for r in escalations],
        "db_path": _DB_PATH,
    }
