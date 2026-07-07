"""A stub REMOTE frontier — an OpenAI-shaped endpoint with ~1.5s latency.

Purpose: deployment-shaped stress runs. A real install's frontier is a remote
API, so the local box never hosts a second LLM. Pointing the gateway's frontier
tier here keeps Ollama single-model (no swap thrash) while still exercising the
escalation path's latency and accounting.

HONEST LABEL: this simulates frontier LATENCY and API shape only. Its canned
answers carry no meaning — never read verification pass-rates off a stub run.

    python tests/stub_frontier.py   # serves on :8299
"""
from __future__ import annotations

import time
import uuid

import uvicorn
from fastapi import FastAPI

app = FastAPI()


@app.post("/v1/chat/completions")
def chat(body: dict):
    time.sleep(1.5)   # typical frontier round-trip
    prompt_chars = sum(len(str(m.get("content", ""))) for m in body.get("messages", []))
    tin = max(prompt_chars // 4, 1)
    text = ("Per the published policy: outgoing domestic wire transfers cost $25 and "
            "incoming wires are free. That is not covered in our published policy "
            "beyond what is stated.")
    return {
        "id": f"stub-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body.get("model", "stub-frontier"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": tin, "completion_tokens": 40,
                  "total_tokens": tin + 40},
    }


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8299, log_level="warning")
