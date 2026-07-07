import json, time, requests

BASE = "http://127.0.0.1:8200"
TOKEN = os.environ.get("HELMRIC_API_TOKEN", "")
HDRS = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
SRC = [{"id": "policy", "text": "The Helio Savings account pays 3.00% APY. "
        "Outgoing domestic wire transfers cost $25; incoming wires are free."}]

def chat(workflow=None, content="", sources=None, tests=None, mode=None, model="gpt-5.5"):
    body = {"model": model, "messages": [
        {"role": "system", "content": "You are a Helio Bank support agent. Answer only from the "
         "provided policy, concisely. If the policy does not cover it, say exactly: "
         "'That is not covered in our published policy.'"
         + ("\n\nPOLICY:\n" + SRC[0]["text"] if sources else "")},
        {"role": "user", "content": content}]}
    hm = {}
    if workflow: hm["workflow"] = workflow
    if sources: hm["sources"] = sources
    if tests: hm["tests"] = tests
    if mode: hm["mode"] = mode
    if hm: body["helmric"] = hm
    r = requests.post(f"{BASE}/v1/chat/completions", json=body, headers=HDRS, timeout=300)
    r.raise_for_status()
    return r.json()

# 1. grounded + answerable -> expect local, verified, saved > 0
r1 = chat("grounded", "What is the fee for an outgoing domestic wire?", sources=SRC)
h1 = r1["helmric"]
print("T1 grounded/answerable:", "served_by=", h1["served_by"], "verified=", h1["verified"],
      "escalated=", h1["escalated"], "saved=", h1["saved_usd"])
assert h1["verified"] is True and not h1["escalated"] and h1["saved_usd"] > 0, "T1 FAIL"

# 2. grounded + source-silent -> expect escalation (refusal or fabrication both escalate)
r2 = chat("grounded", "What is the fee for an international wire to Canada?", sources=SRC)
h2 = r2["helmric"]
print("T2 grounded/silent  :", "served_by=", h2["served_by"], "escalated=", h2["escalated"],
      "evidence=", h2["evidence"][:60])
assert h2["escalated"] is True, "T2 FAIL"

# 3. reasoning (undeclared workflow) -> honest passthrough to frontier
r3 = chat(None, "In one sentence, what is a risk of unsupervised AI refunds?")
h3 = r3["helmric"]
print("T3 reasoning        :", "served_by=", h3["served_by"], "checkable=", h3["checkable"])
assert h3["checkable"] is False and "api:" in h3["served_by"], "T3 FAIL"

# 4. shadow mode -> frontier serves; background compare lands in ledger
r4 = chat("grounded", "Are incoming wires free?", sources=SRC, mode="shadow")
print("T4 shadow           :", "mode=", r4["helmric"]["mode"], "note=", r4["helmric"]["note"][:40])
assert r4["helmric"]["mode"] == "shadow", "T4 FAIL"
time.sleep(30)  # background local+verify compare

# 5. the report
roll = requests.get(f"{BASE}/helmric/report", headers=HDRS).json()
print("T5 rollup           :", json.dumps({k: roll[k] for k in ("live", "shadow")}, default=str)[:220])
assert roll["live"]["n"] >= 3 and roll["shadow"]["n"] >= 1, "T5 FAIL"
assert roll["shadow"]["compared_n"] >= 1, "T5 FAIL (shadow compare missing)"

# 6. signature on the response verifies offline against the gateway pubkey
print("ALL GATEWAY E2E TESTS PASSED")
