"""The three contracts that make the gateway a framework, not a pile of special cases.

The chassis speaks these and nothing else. Any model plugs in as an Engine; any task's
verification plugs in as a Verifier. Correctness is task-specific (code = run tests,
grounded = NLI), so we do NOT generalize the verifier — we generalize its INTERFACE.

Verification checks the OUTPUT, not the model — so it is model-agnostic for free: a new
open model plugs in as an Engine and every Verifier works on its output unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol


# --- what an Engine returns ---------------------------------------------------------
@dataclass
class Generation:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0          # $0 for a local engine; real price for an API engine
    engine_name: str = ""
    tier: str = ""                 # "local" | "frontier"


# --- what a Verifier returns --------------------------------------------------------
@dataclass
class Verdict:
    verified: bool                 # did the output pass this task's check?
    confidence: float = 0.0        # 0..1 where meaningful (1.0 for deterministic checks)
    evidence: str = ""             # human-readable why (the flagged claim, the failing test…)
    verifier_name: str = ""
    checkable: bool = True         # False = this task cannot be verified (honest passthrough)


# --- the ENGINE contract: any model implements this ---------------------------------
class Engine(Protocol):
    name: str
    tier: str
    def generate(self, system: str, prompt: str) -> Generation: ...


# --- the VERIFIER contract: any task's check implements this ------------------------
class Verifier(Protocol):
    name: str
    def check(self, output: str, ground_truth_signal) -> Verdict: ...
    # ground_truth_signal is task-specific: source docs (grounded), a test suite (code),
    # or None (unverifiable). The chassis passes it through opaque.


# --- a workflow policy: binds engines + a verifier + the escalation rule ------------
@dataclass
class WorkflowPolicy:
    name: str
    engine_tiers: list              # ordered: try [0] first (cheap), escalate up the list
    verifier: object                # a Verifier
    escalate_on_unverified: bool = True
    sign: bool = True
    # Appended to the system prompt for LOCAL tiers only. The customer's question is
    # never changed and the frontier sees the original prompt untouched; this only
    # disciplines the cheap attempt (small models embellish when asked to be thorough,
    # and embellishment fails verification — costing the escalation it caused).
    local_system_suffix: str = ""


# --- the full result the chassis returns --------------------------------------------
@dataclass
class RunResult:
    output: str
    workflow: str
    answered_by: str               # which engine's output shipped
    escalated: bool
    verdict: Verdict
    cost_usd: float                # what this request actually cost
    cost_if_all_frontier: float    # the honest baseline (estimate — see report notes)
    tokens_in: int = 0
    tokens_out: int = 0
    signature: Optional[str] = None
    trace: list = field(default_factory=list)   # per-step {engine, tier, verified, cost}
