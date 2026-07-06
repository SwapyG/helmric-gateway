"""CodeVerifier — verification by EXECUTION, not NLI. Proves the verifier contract
generalizes: same chassis, a completely different kind of check.

For code, "correct" isn't groundedness — it's *does it run and pass the tests*. So the
ground_truth_signal is a test suite. We extract the code from the model's output, write
it + the tests to a temp file, run it in a subprocess, and pass iff every test passes.
Deterministic and unfakeable — no confidence threshold, it either passes or it doesn't.

Cheap model writes -> tests verify -> pass? ship (free) : escalate to the frontier.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile

from .contracts import Verdict


def _extract_code(text: str) -> str:
    """Pull the python code from a model reply (```python fences, or the whole thing)."""
    m = re.search(r"```(?:python)?\s*(.*?)```", text, re.DOTALL)
    return (m.group(1) if m else text).strip()


class CodeVerifier:
    """ground_truth_signal = a string of pytest-style asserts / a test function that the
    model's code must satisfy. We run (code + tests) and pass iff it exits 0."""
    name = "code:tests"

    def __init__(self, timeout_s: int = 15):
        self._timeout = timeout_s

    def check(self, output: str, ground_truth_signal) -> Verdict:
        code = _extract_code(output)
        tests = ground_truth_signal or ""
        program = code + "\n\n" + tests + "\n\nprint('ALL_TESTS_PASSED')\n"
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
                f.write(program)
                path = f.name
            r = subprocess.run([sys.executable, path], capture_output=True,
                               text=True, timeout=self._timeout)
            os.unlink(path)
        except subprocess.TimeoutExpired:
            return Verdict(verified=False, confidence=1.0,
                           evidence="code timed out (possible infinite loop)", verifier_name=self.name)
        except Exception as e:
            return Verdict(verified=False, confidence=1.0,
                           evidence=f"could not run: {e}", verifier_name=self.name)

        if r.returncode == 0 and "ALL_TESTS_PASSED" in r.stdout:
            return Verdict(verified=True, confidence=1.0,
                           evidence="all tests passed", verifier_name=self.name)
        err = (r.stderr or r.stdout or "").strip().splitlines()
        why = err[-1] if err else "tests failed"
        return Verdict(verified=False, confidence=1.0,
                       evidence=f"tests failed: {why[:120]}", verifier_name=self.name)
