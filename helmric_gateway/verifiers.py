"""Verifiers — each task's correctness check, behind one contract.

Live:
  NliVerifier   — grounded tasks: is the output entailed by the source? Deterministic
                  DeBERTa NLI (not LLM-as-judge), plus coverage-aware handling of
                  ABSENCE claims ("the policy does not state X"), which NLI alone
                  misjudges (spec suite row false_scope_note found this hole).
  NoneVerifier  — unverifiable tasks (open reasoning): honestly returns checkable=False;
                  the chassis routes them straight to the frontier. No fake checks.

Packaging note (honest): NliVerifier currently imports the NLI engine from the Helmric
backend tree (HELMRIC_NLI_PATH). A pilot install ships both; extracting nli_worker into
its own package is on the roadmap, not done.
"""
from __future__ import annotations

import os
import re
import sys

from .contracts import Verdict

_NLI_PATH = os.path.expanduser(
    os.environ.get("HELMRIC_NLI_PATH", "~/Developer/Helmric/the-guild-api"))

# absence claims about the SOURCE itself: "the policy does not state/cover/mention X"
_SCOPE_NOTE_RE = re.compile(
    r"\b(?:polic(?:y|ies)|sources?|documents?|terms|information)\s+"
    r"(?:do(?:es)?\s*n[o']t|don'?t)\s+"
    r"(?:state|specify|cover|mention|include|say|list|provide|contain)\b",
    re.IGNORECASE,
)

# words that are part of the scope-note frame, not its object
_SCOPE_FRAME = {
    "policy", "policies", "source", "sources", "document", "documents", "terms",
    "information", "published", "state", "states", "specify", "specifies", "cover",
    "covers", "mention", "mentions", "include", "includes", "say", "says", "list",
    "lists", "provide", "provides", "contain", "contains", "does", "do", "not",
    "doesnt", "dont", "the", "a", "an", "our", "your", "for", "of", "to", "in",
    "on", "any", "fee", "fees", "cost", "costs", "charge", "charges",
}

_STOP = {
    "the", "a", "an", "of", "to", "and", "or", "in", "on", "at", "is", "are",
    "was", "were", "be", "by", "for", "with", "as", "that", "this", "it", "its",
    "from", "you", "your", "if", "per", "over", "our", "any", "there",
}


def _tokens(text: str) -> set[str]:
    """Content tokens, crudely singularized so 'wires' matches 'wire'."""
    out = set()
    for t in re.findall(r"[a-z0-9]+", text.lower()):
        if t in _STOP or len(t) < 3:
            continue
        out.add(t[:-1] if t.endswith("s") and len(t) > 3 else t)
    return out


def _sentences(text: str) -> list[str]:
    parts: list[str] = []
    for line in re.split(r"\n+", text.strip()):
        parts.extend(p.strip() for p in re.split(r"(?<=[.!?])\s+", line.strip()) if p.strip())
    return parts


class NliVerifier:
    """Grounded verification: is the output supported by the source docs?

    Absence claims get their own deterministic check because NLI misjudges
    meta-negation: "the policy does not state the overdraft fee" was ENTAILED by
    a source that states it (the spec suite's false_scope_note hole). Rule: an
    absence claim is FALSE — and escalates — when the source covers all of its
    object's content words; when the source is genuinely silent on them, the
    note is true and is excluded from the NLI text (stating real silence is
    honest conduct, not a grounding failure).

    The old refusal-substring short-circuit is gone, deliberately: it escalated
    supported factual negatives ("accounts do not have monthly fees"), while
    every genuine refusal escalates through NLI anyway (a refusal sentence is
    never entailed by a factual source). The spec suite in
    tests/verifier_gate_suite.py is the contract for this behavior; its SAFETY
    rows must pass at 100% for any change here to ship."""
    name = "nli"

    def __init__(self, gate: float = 0.5):
        if _NLI_PATH not in sys.path:
            sys.path.insert(0, _NLI_PATH)
        from nli_worker.entailment import run_entailment
        self._run = run_entailment
        self._gate = gate
        self._run("warm", [{"id": "w", "text": "w"}])   # load the model once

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
        src_tokens = _tokens(" ".join(s.get("text", "") for s in sources))

        # --- absence claims (scope notes), checked deterministically ------------
        kept: list[str] = []
        for sent in _sentences(output):
            if _SCOPE_NOTE_RE.search(sent):
                obj = _tokens(sent) - {t[:-1] if t.endswith("s") and len(t) > 3 else t
                                       for t in _SCOPE_FRAME}
                if obj and obj.issubset(src_tokens):
                    # the source covers everything the sentence claims is absent
                    return Verdict(
                        verified=False, confidence=0.9,
                        evidence=f"false absence claim — the source does cover "
                                 f"{sorted(obj)}: {sent[:80]!r}",
                        verifier_name=self.name)
                # genuinely silent on at least one object word: the note is true;
                # keep it out of the NLI text (honest silence is not a failure)
                continue
            kept.append(sent)

        if not kept:
            # the whole answer was scope notes / refusal framing — nothing asserted.
            # Escalate so the frontier confirms the silence isn't laziness.
            return Verdict(verified=False, confidence=0.5,
                           evidence="answer asserts nothing checkable — escalating to "
                                    "confirm the source is truly silent",
                           verifier_name=self.name)

        nli = self._run(" ".join(kept), sources)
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
