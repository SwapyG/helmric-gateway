"""Verifiers — each task's correctness check, behind one contract.

Live:
  NliVerifier   — grounded tasks: is the output entailed by the source? Deterministic
                  DeBERTa NLI (not LLM-as-judge).
  NoneVerifier  — unverifiable tasks (open reasoning): honestly returns checkable=False;
                  the chassis routes them straight to the frontier. No fake checks.

Packaging note (honest): NliVerifier currently imports the NLI engine from the Helmric
backend tree (HELMRIC_NLI_PATH). A pilot install ships both; extracting nli_worker into
its own package is on the roadmap, not done.
"""
from __future__ import annotations

import os
import sys

from .contracts import Verdict

_NLI_PATH = os.path.expanduser(
    os.environ.get("HELMRIC_NLI_PATH", "~/Developer/Helmric/the-guild-api"))


class NliVerifier:
    """Grounded verification: is the output supported by the source docs?
    ground_truth_signal = the source text (str) or list of {id, text} dicts."""
    name = "nli"

    def __init__(self, gate: float = 0.5):
        if _NLI_PATH not in sys.path:
            sys.path.insert(0, _NLI_PATH)
        from nli_worker.entailment import run_entailment
        self._run = run_entailment
        self._gate = gate
        self._run("warm", [{"id": "w", "text": "w"}])   # load the model once

    # A refusal ("not covered") makes no FALSE claim, so it is not a grounding failure.
    # BUT it may be a LAZY refusal of an answerable question. We can't tell locally
    # without re-answering, so we do NOT auto-trust a refusal: it escalates, and the
    # frontier either answers (lazy refusal caught) or also refuses (source truly silent).
    _REFUSAL = (
        "not covered", "not in our", "don't have", "do not have", "no information",
        "not able to", "cannot find", "isn't covered", "not specified", "not stated",
        "not available in", "not part of our published",
    )

    def check(self, output: str, ground_truth_signal) -> Verdict:
        if isinstance(ground_truth_signal, str):
            sources = [{"id": "src", "text": ground_truth_signal}]
        elif isinstance(ground_truth_signal, list):
            sources = [
                s if isinstance(s, dict) else {"id": f"src{i}", "text": str(s)}
                for i, s in enumerate(ground_truth_signal)
            ]
        else:
            sources = [{"id": "src", "text": str(ground_truth_signal)}]

        low = output.lower()
        if any(m in low for m in self._REFUSAL):
            return Verdict(verified=False, confidence=0.5,
                           evidence="refusal — escalating to confirm the source is truly silent",
                           verifier_name=self.name)
        nli = self._run(output, sources)
        bad = [x for x in (nli.get("contradicted") or []) if float(x.get("confidence", 0)) >= self._gate]
        bad += [x for x in (nli.get("neutral") or []) if float(x.get("confidence", 0)) >= self._gate]
        if bad:
            worst = max(bad, key=lambda x: x.get("confidence", 0))
            return Verdict(verified=False, confidence=float(worst.get("confidence", 0)),
                           evidence=f"unsupported by source: {worst.get('sentence', '')[:100]!r}",
                           verifier_name=self.name)
        return Verdict(verified=True, confidence=1.0,
                       evidence="every claim supported by the source", verifier_name=self.name)


class NoneVerifier:
    """For tasks with no possible verifier (open reasoning, creative). Honest: it does
    not pretend to check. checkable=False routes the request straight to the frontier."""
    name = "none"

    def check(self, output: str, ground_truth_signal) -> Verdict:
        return Verdict(verified=False, confidence=0.0, checkable=False,
                       evidence="this workflow has no verifier; routed to the frontier model",
                       verifier_name=self.name)
