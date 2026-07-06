# Helmric Gateway

An OpenAI-compatible endpoint with verified model routing inside. A cheap local
model answers first, a deterministic verifier checks the output, and the request
escalates to your frontier model only when the check fails. Every request is
ledgered and signed. Cost falls out; the record is the evidence.

The gateway never routes to a cheap model unless a verifier stands behind the
switch. Requests with no declared workflow pass through to your frontier model
untouched, at full price, honestly.

## Integrate (one line)

Point your OpenAI SDK at the gateway and declare a workflow per request:

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8200/v1", api_key="unused")

r = client.chat.completions.create(
    model="gpt-5.5",
    messages=[{"role": "system", "content": SYSTEM},
              {"role": "user", "content": question}],
    extra_body={"helmric": {
        "workflow": "grounded",                        # grounded | coding | reasoning
        "sources": [{"id": "policy", "text": POLICY}],  # ground truth for `grounded`
        # "tests": "assert f(2) == 4",                 # ground truth for `coding`
        # "mode": "shadow",                            # audit mode (see below)
    }},
)
print(r.model_extra["helmric"])   # verified, served_by, cost, savings, signature
```

## Modes

- **live** (default): verified routing serves the request. Savings are real.
- **shadow**: your frontier serves every request untouched; the local+verify
  path runs in the background and the ledger records what it would have done.
  Zero-risk audit data — this is how a savings audit runs on real traffic.

## Run

```bash
export OPENAI_API_KEY=sk-...                 # your frontier key (yours, not ours)
export HELMRIC_LOCAL_MODEL=qwen2.5:7b        # any Ollama model
export HELMRIC_FRONTIER_MODEL=gpt-5.5        # any OpenAI-compatible model
python -m helmric_gateway serve --port=8200
python -m helmric_gateway report --days=30   # the savings + trust report
python -m helmric_gateway pubkey             # the gateway's signing key
```

Config: `HELMRIC_MODE` (live|shadow), `HELMRIC_FRONTIER_BASE_URL` (any
OpenAI-compatible provider), `HELMRIC_CODE_MODEL` (optional code-capable local
model), `HELMRIC_DB`, `HELMRIC_GATEWAY_KEY`, `HELMRIC_PRICING`
("model=in,out;..." per-1M-token overrides), `OLLAMA_URL`.

## What "verified" means (and what it does not)

Verified means the answer passed this workflow's specific check: grounded =
every claim supported by the sources YOU declared; coding = the tests YOU
provided passed. It never means "correct in general". The correctness of the
sources themselves is not checked, and a silent request means nothing moved
within what the verifier watches — not that nothing moved. The report prints
these limits on every page.

## Known limits (v0.1)

- No streaming: verification needs the full output before it can stand behind
  it. `stream=true` returns a clear error.
- The NLI verifier imports from the Helmric backend tree (`HELMRIC_NLI_PATH`);
  a pilot install ships both. Standalone packaging is roadmap.
- Single conversation turn is assumed for generation quality; multi-turn
  transcripts are concatenated.
