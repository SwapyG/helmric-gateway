"""Workflow policies — the config that binds engine tiers + a verifier + escalation.

The CLIENT declares the workflow per request (helmric.workflow); no fragile
auto-classification. Undeclared requests default to "reasoning": honest passthrough
to the frontier, because unverified switching is exactly what we refuse to do.
"""
from __future__ import annotations

from .code_verifier import CodeVerifier
from .contracts import WorkflowPolicy
from .verifiers import NliVerifier, NoneVerifier


def build_workflows(local_engine, frontier_engine, code_local_engine=None) -> dict:
    """Wire the policies with concrete engines + verifiers. Called once at startup."""
    nli = NliVerifier()
    none = NoneVerifier()

    workflows = {
        "grounded": WorkflowPolicy(
            name="grounded",
            engine_tiers=[local_engine, frontier_engine],
            verifier=nli,
            escalate_on_unverified=True,
            sign=True,
        ),
        "reasoning": WorkflowPolicy(
            name="reasoning",
            engine_tiers=[frontier_engine],   # no cheap tier — can't verify open reasoning
            verifier=none,
            escalate_on_unverified=False,
            sign=True,
        ),
    }
    workflows["coding"] = WorkflowPolicy(
        name="coding",
        engine_tiers=[code_local_engine or local_engine, frontier_engine],
        verifier=CodeVerifier(),
        escalate_on_unverified=True,
        sign=True,
    )
    return workflows


KNOWN = ["grounded", "reasoning", "coding"]
