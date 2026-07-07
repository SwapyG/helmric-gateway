"""The chassis — router + execution loop + signing. Speaks only the three contracts.

The loop (per the declared workflow's policy):
  try the cheapest engine tier -> verify the output ->
    verified            -> ship it (~$0 if local)
    not, and escalate   -> next tier (frontier) -> verify -> ship
    not, and no escalate-> ship anyway with the verdict attached
  then sign the record with the gateway's own Ed25519 key.

Cost is the outcome (ration the frontier). The signed record is the evidence.
"""
from __future__ import annotations

import hashlib
import time

from .contracts import RunResult, Verdict
from .signing import sign_record


def _sha(s: str) -> str:
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()[:16]


class Helmric:
    def __init__(self, workflows: dict, frontier_engine_for_baseline=None):
        self._workflows = workflows
        self._frontier = frontier_engine_for_baseline   # prices the honest baseline

    def run(self, workflow: str, system: str, prompt: str, ground_truth_signal=None) -> RunResult:
        if workflow not in self._workflows:
            raise ValueError(f"unknown workflow {workflow!r}; known: {list(self._workflows)}")
        policy = self._workflows[workflow]

        trace = []
        shipped = None
        final_verdict: Verdict | None = None
        escalated = False
        cost = 0.0
        first_tokens = (0, 0)

        suffix = getattr(policy, "local_system_suffix", "") or ""
        for i, engine in enumerate(policy.engine_tiers):
            # discipline applies to LOCAL tiers only; the frontier gets the
            # customer's system prompt exactly as written.
            eng_system = system + suffix if engine.tier == "local" else system
            gen = engine.generate(eng_system, prompt)
            cost += gen.cost_usd
            if i == 0:
                first_tokens = (gen.tokens_in, gen.tokens_out)

            verdict = policy.verifier.check(gen.text, ground_truth_signal)
            trace.append({"engine": gen.engine_name, "tier": gen.tier,
                          "verified": verdict.verified, "checkable": verdict.checkable,
                          "cost": round(gen.cost_usd, 6)})

            if not verdict.checkable:                 # unverifiable: frontier IS the answer
                shipped, final_verdict = gen, verdict
                escalated = i > 0
                break
            if verdict.verified:                      # verified: done
                shipped, final_verdict = gen, verdict
                escalated = i > 0
                break
            if not policy.escalate_on_unverified or i == len(policy.engine_tiers) - 1:
                shipped, final_verdict = gen, verdict  # nothing better to try
                escalated = i > 0
                break
            escalated = True                          # loop continues to the next tier

        # honest baseline: what the FIRST tier's workload would have cost on the frontier.
        cost_all_frontier = cost
        if self._frontier is not None and hasattr(self._frontier, "price_for"):
            cost_all_frontier = self._frontier.price_for(*first_tokens)

        signature = None
        if policy.sign:
            signature = sign_record({
                "ts": round(time.time(), 3),
                "workflow": workflow,
                "engine": shipped.engine_name,
                "escalated": escalated,
                "verified": final_verdict.verified,
                "checkable": final_verdict.checkable,
                "verifier": final_verdict.verifier_name,
                "prompt_sha": _sha(prompt),
                "output_sha": _sha(shipped.text),
            })

        return RunResult(
            output=shipped.text, workflow=workflow, answered_by=shipped.engine_name,
            escalated=escalated, verdict=final_verdict, cost_usd=round(cost, 6),
            cost_if_all_frontier=round(cost_all_frontier, 6),
            tokens_in=shipped.tokens_in, tokens_out=shipped.tokens_out,
            signature=signature, trace=trace,
        )
