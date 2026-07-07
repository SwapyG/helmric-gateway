"""Engines — any model behind the Engine contract. Local (Ollama, $0/query) and API
(OpenAI-compatible: OpenAI, DeepSeek, etc.). A new open model plugs in here with no
change to verifiers or the chassis.
"""
from __future__ import annotations

import os

import requests

from .contracts import Generation

# Per-1M-token prices (input, output), June 2026. API engines only; local is $0.
# Override/extend via HELMRIC_PRICING env: "model=in,out;model2=in,out".
PRICING = {
    "gpt-5.5":       (5.00, 30.00),
    "gpt-5.4":       (3.00, 15.00),
    "deepseek-chat": (0.14,  0.28),
}


def _load_pricing_overrides() -> None:
    raw = os.environ.get("HELMRIC_PRICING", "")
    for part in raw.split(";"):
        if "=" in part:
            model, prices = part.split("=", 1)
            try:
                pi, po = prices.split(",")
                PRICING[model.strip()] = (float(pi), float(po))
            except ValueError:
                pass


_load_pricing_overrides()


# One gate for ALL local generation (live + shadow): the box degrades badly when
# more requests hit the local model than it can hold KV caches for. Requests queue
# here, visibly, instead of melting Ollama. Size it to OLLAMA_NUM_PARALLEL.
_LOCAL_GATE = __import__("threading").BoundedSemaphore(
    int(os.environ.get("HELMRIC_LOCAL_CONCURRENCY", "2")))


class LocalEngine:
    """A model served locally by Ollama. Cost is $0 (your hardware)."""
    tier = "local"

    def __init__(self, model: str, ollama_url: str | None = None):
        self.model = model
        self.name = f"local:{model}"
        self._url = (ollama_url or os.environ.get("OLLAMA_URL", "http://localhost:11434")).rstrip("/")

    def generate(self, system: str, prompt: str) -> Generation:
        with _LOCAL_GATE:
            return self._generate(system, prompt)

    def _generate(self, system: str, prompt: str) -> Generation:
        r = requests.post(f"{self._url}/api/chat", timeout=180, json={
            "model": self.model, "stream": False,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": prompt}],
            "options": {"temperature": 0.2},
        })
        r.raise_for_status()
        j = r.json()
        return Generation(
            text=j.get("message", {}).get("content", "").strip(),
            tokens_in=j.get("prompt_eval_count", 0),
            tokens_out=j.get("eval_count", 0),
            cost_usd=0.0,
            engine_name=self.name, tier=self.tier,
        )


class ApiEngine:
    """Any OpenAI-compatible API model. base_url switches provider (OpenAI vs DeepSeek)."""
    tier = "frontier"

    def __init__(self, model: str, tier: str = "frontier",
                 api_key_env: str = "OPENAI_API_KEY", base_url: str | None = None):
        from openai import OpenAI
        self.model = model
        self.name = f"api:{model}"
        self.tier = tier
        key = os.environ.get(api_key_env)
        self._client = OpenAI(api_key=key, base_url=base_url) if base_url else OpenAI(api_key=key)
        self._pi, self._po = PRICING.get(model, (0.0, 0.0))

    def generate(self, system: str, prompt: str) -> Generation:
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        for extra in ({"temperature": 0.2}, {}):     # tolerate GPT-5.x param differences
            try:
                r = self._client.chat.completions.create(model=self.model, messages=msgs, **extra)
                break
            except Exception as e:
                if "temperature" in str(e).lower() and extra:
                    continue
                raise
        u = r.usage
        cost = (u.prompt_tokens * self._pi + u.completion_tokens * self._po) / 1_000_000
        return Generation(
            text=(r.choices[0].message.content or "").strip(),
            tokens_in=u.prompt_tokens, tokens_out=u.completion_tokens,
            cost_usd=cost, engine_name=self.name, tier=self.tier,
        )

    def price_for(self, tokens_in: int, tokens_out: int) -> float:
        """Used for the honest all-frontier baseline (an ESTIMATE: the frontier model
        may have produced a different-length answer; the report labels it as such)."""
        return (tokens_in * self._pi + tokens_out * self._po) / 1_000_000
