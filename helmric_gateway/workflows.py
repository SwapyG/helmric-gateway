"""Workflow policies — the config that binds engine tiers + a verifier + escalation.

The CLIENT declares the workflow per request (helmric.workflow); no fragile
auto-classification. Undeclared requests default to "reasoning": honest passthrough
to the frontier, because unverified switching is exactly what we refuse to do.
"""
from __future__ import annotations

from .code_verifier import CodeVerifier
from .contracts import WorkflowPolicy
from .verifiers import NliVerifier, NoneVerifier


# Local-tier discipline for grounded work: a small model told to "be thorough"
# volunteers rationale and reassurances the source never states — each one a
# verification failure that costs an escalation. Constraining the CHEAP attempt
# to stated facts raises the pass rate without weakening any check (the verifier
# still gates the output; the frontier still sees the original prompt).
# Toggle with HELMRIC_LOCAL_DISCIPLINE=0 to measure the difference.
import os

GROUNDED_DISCIPLINE = (
    "\n\nSTRICT SOURCE DISCIPLINE: State only facts that appear in the provided "
    "policy or sources. Do not add explanations, rationale, reassurances, or "
    "general statements the sources do not make. Do not comment on what the "
    "sources cover or omit. Never invent an answer the sources do not contain."
)


def build_workflows(local_engine, frontier_engine, code_local_engine=None) -> dict:
    """Wire the policies with concrete engines + verifiers. Called once at startup.

    HELMRIC_VERIFIER selects the grounded verifier:
      cloud — the product path (locked architecture): verification by the Helmric
              platform's /verify, verdict accepted only with a valid signature.
      local — DEV RIG ONLY: in-process NLI. Never ships in the desktop build;
              a locally produced verdict is not Helmric-attested.
    """
    mode = os.environ.get("HELMRIC_VERIFIER", "local").lower()
    if mode == "cloud":
        from .http_verifier import HttpNliVerifier
        nli = HttpNliVerifier()
    else:
        nli = NliVerifier()
    none = NoneVerifier()
    discipline = GROUNDED_DISCIPLINE if os.environ.get(
        "HELMRIC_LOCAL_DISCIPLINE", "1") != "0" else ""

    workflows = {
        "grounded": WorkflowPolicy(
            name="grounded",
            engine_tiers=[local_engine, frontier_engine],
            verifier=nli,
            escalate_on_unverified=True,
            sign=True,
            local_system_suffix=discipline,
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
