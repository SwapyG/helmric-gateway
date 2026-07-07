"""Stress test — built to embarrass the gateway, not to flatter it.

Phases:
  P1  sequential baseline     — single-request latency per workload type
  P2  live-mode concurrency   — realistic mix at C=8: contention, errors, p95
  P3  shadow burst            — the audit scenario: responses must stay fast while
                                the compare backlog drains; measures DRAIN TIME
  P4  (continuous)            — health-endpoint probes every 5s across all phases:
                                if the threadpool starves, this is where it shows

Run against a dedicated server (default :8201) with a throwaway ledger:
    python tests/stress_gateway.py [BASE_URL]

Prints a STRESS REPORT with the honest numbers, including the ugly ones.
"""
from __future__ import annotations

import json
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

TOKEN = __import__("os").environ.get("HELMRIC_API_TOKEN", "")
HDRS = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8201"

SRC = [{"id": "policy", "text": "The Helio Savings account pays 3.00% APY. "
        "Outgoing domestic wire transfers cost $25; incoming wires are free. "
        "The standard daily ACH transfer limit is $10,000 for verified accounts. "
        "There are no monthly account fees."}]

ANSWERABLE = [
    "What APY does the savings account pay?",
    "How much is an outgoing domestic wire?",
    "Are incoming wires free?",
    "Is there a monthly account fee?",
    "What's the daily ACH transfer limit?",
]
SILENT = [
    "What's the international wire fee?",
    "What's the minimum opening deposit?",
    "Do you offer business accounts?",
]
REASONING = [
    "In one sentence, name a risk of AI agents issuing refunds.",
    "In one sentence, why do banks verify wire recipients?",
]


def _body(kind: str, i: int, mode: str | None = None) -> dict:
    if kind == "answerable":
        q, wf, src = ANSWERABLE[i % len(ANSWERABLE)], "grounded", SRC
    elif kind == "silent":
        q, wf, src = SILENT[i % len(SILENT)], "grounded", SRC
    else:
        q, wf, src = REASONING[i % len(REASONING)], "reasoning", None
    body = {"model": "stress", "messages": [
        {"role": "system", "content": "You are a Helio Bank support agent. Answer ONLY "
         "from these facts, concisely. If the facts do not cover the question, say "
         "exactly: 'That is not covered in our published policy.'\n\n" + SRC[0]["text"]},
        {"role": "user", "content": q}]}
    hm: dict = {"workflow": wf}
    if src:
        hm["sources"] = src
    if mode:
        hm["mode"] = mode
    body["helmric"] = hm
    return body


def _fire(kind: str, i: int, mode: str | None = None) -> dict:
    t0 = time.time()
    try:
        r = requests.post(f"{BASE}/v1/chat/completions", json=_body(kind, i, mode), headers=HDRS, timeout=600)
        ok = r.status_code == 200
        h = r.json().get("helmric", {}) if ok else {}
        return {"ok": ok, "status": r.status_code, "latency": time.time() - t0,
                "kind": kind, "escalated": h.get("escalated"), "verified": h.get("verified")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": f"EXC:{type(e).__name__}", "latency": time.time() - t0,
                "kind": kind}


def _mix(n: int) -> list[str]:
    kinds = []
    for i in range(n):                    # ~70/15/15 support-desk mix
        kinds.append("answerable" if i % 10 < 7 else ("silent" if i % 10 < 8 else "reasoning"))
    return kinds


def _pctl(xs, p):
    # method="inclusive" stays bounded by the observed data — the default exclusive
    # method EXTRAPOLATES beyond max on small samples (round-2 printed p95 > max).
    if not xs:
        return 0
    if len(xs) < 2:
        return xs[0]
    return statistics.quantiles(xs, n=100, method="inclusive")[p - 1]


def _summ(results: list[dict], label: str) -> dict:
    lats = [r["latency"] for r in results if r["ok"]]
    errs = [r for r in results if not r["ok"]]
    out = {
        "label": label, "n": len(results), "errors": len(errs),
        "p50": round(_pctl(lats, 50), 2) if lats else None,
        "p95": round(_pctl(lats, 95), 2) if lats else None,
        "max": round(max(lats), 2) if lats else None,
    }
    print(f"  {label}: n={out['n']} errors={out['errors']} "
          f"p50={out['p50']}s p95={out['p95']}s max={out['max']}s")
    for e in errs[:5]:
        print(f"    error: {e['kind']} -> {e['status']}")
    return out


# --- continuous probes ----------------------------------------------------------------
_probe_stop = threading.Event()
_health_samples: list[float] = []
_rss_samples: list[int] = []


def _server_pid() -> str | None:
    try:
        port = BASE.rsplit(":", 1)[1]
        out = subprocess.run(["lsof", "-ti", f":{port}"], capture_output=True, text=True)
        return out.stdout.strip().splitlines()[0] if out.stdout.strip() else None
    except Exception:  # noqa: BLE001
        return None


def _probes() -> None:
    pid = _server_pid()
    while not _probe_stop.is_set():
        t0 = time.time()
        try:
            requests.get(f"{BASE}/helmric/ping", timeout=30)
            _health_samples.append(time.time() - t0)
        except Exception:  # noqa: BLE001
            _health_samples.append(30.0)   # a timed-out probe counts as 30s, honestly
        if pid:
            try:
                rss = subprocess.run(["ps", "-o", "rss=", "-p", pid],
                                     capture_output=True, text=True).stdout.strip()
                if rss:
                    _rss_samples.append(int(rss) // 1024)   # MB
            except Exception:  # noqa: BLE001
                pass
        _probe_stop.wait(5.0)


def _shadow_rows() -> tuple[int, int]:
    roll = requests.get(f"{BASE}/helmric/report", headers=HDRS, timeout=30).json()
    sh = roll.get("shadow") or {}
    return int(sh.get("n") or 0), int(sh.get("compared_n") or 0)


def main() -> int:
    print(f"target: {BASE}")
    requests.get(f"{BASE}/helmric/ping", timeout=10).raise_for_status()
    probe_thread = threading.Thread(target=_probes, daemon=True)
    probe_thread.start()
    report: dict = {}
    t_start = time.time()

    # P1 — sequential baseline
    print("\nP1 sequential baseline (12 requests)")
    p1 = [_fire(k, i) for i, k in enumerate(
        ["answerable"] * 6 + ["silent"] * 3 + ["reasoning"] * 3)]
    report["p1_all"] = _summ(p1, "all")
    for kind in ("answerable", "silent", "reasoning"):
        report[f"p1_{kind}"] = _summ([r for r in p1 if r["kind"] == kind], kind)

    # P2 — live concurrency, realistic mix
    N2, C2 = 32, 8
    print(f"\nP2 live concurrency (N={N2}, C={C2}, mix 70/15/15)")
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=C2) as ex:
        futs = [ex.submit(_fire, k, i) for i, k in enumerate(_mix(N2))]
        p2 = [f.result() for f in as_completed(futs)]
    p2_wall = time.time() - t0
    report["p2"] = _summ(p2, "live-concurrent")
    report["p2"]["wall_s"] = round(p2_wall, 1)
    report["p2"]["throughput_rpm"] = round(N2 / p2_wall * 60, 1)
    print(f"  wall={p2_wall:.0f}s throughput={report['p2']['throughput_rpm']} req/min")

    # P3 — shadow burst (the audit scenario)
    N3, C3 = 48, 12
    print(f"\nP3 shadow burst (N={N3}, C={C3}) — responses should be fast; "
          f"the question is the drain")
    sh_before, cmp_before = _shadow_rows()
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=C3) as ex:
        futs = [ex.submit(_fire, k, i, "shadow") for i, k in enumerate(_mix(N3))]
        p3 = [f.result() for f in as_completed(futs)]
    p3_wall = time.time() - t0
    report["p3_responses"] = _summ(p3, "shadow-responses")
    report["p3_responses"]["wall_s"] = round(p3_wall, 1)

    # drain: how long until the background compares land in the ledger?
    print(f"  responses done in {p3_wall:.0f}s; waiting for {N3} ledger rows to drain "
          f"(cap 30 min)…")
    drain_cap = time.time() + 1800
    drained_n = 0
    while time.time() < drain_cap:
        n_now, _cmp = _shadow_rows()
        drained_n = n_now - sh_before
        if drained_n >= N3:
            break
        time.sleep(10)
    drain_s = time.time() - t0
    report["p3_drain"] = {
        "rows_expected": N3, "rows_landed": drained_n,
        "drain_s": round(drain_s, 1),
        "drained_all": drained_n >= N3,
        "compare_rate_per_min": round(drained_n / max(drain_s / 60, 0.01), 1),
    }
    print(f"  drain: {drained_n}/{N3} rows in {drain_s:.0f}s "
          f"({report['p3_drain']['compare_rate_per_min']}/min) "
          f"{'COMPLETE' if drained_n >= N3 else 'INCOMPLETE — backlog survived the cap'}")

    # P5 — sustained shadow flood: arrivals must exceed drain capacity. The question
    # is whether the backlog grows unboundedly, and what degrades while it drains.
    if "--flood" in sys.argv:
        N5, C5 = 240, 24
        print(f"\nP5 sustained shadow flood (N={N5}, C={C5}) — overload by design")
        sh_before5, _ = _shadow_rows()
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=C5) as ex:
            futs = [ex.submit(_fire, k, i, "shadow") for i, k in enumerate(_mix(N5))]
            p5 = [f.result() for f in as_completed(futs)]
        p5_wall = time.time() - t0
        report["p5_responses"] = _summ(p5, "flood-responses")
        report["p5_responses"]["wall_s"] = round(p5_wall, 1)
        backlog_peak = 0
        drain_cap5 = time.time() + 2400
        drained5 = 0
        while time.time() < drain_cap5:
            n_now, _ = _shadow_rows()
            drained5 = n_now - sh_before5
            backlog_peak = max(backlog_peak, N5 - drained5)
            if drained5 >= N5:
                break
            time.sleep(10)
        drain5_s = time.time() - t0
        report["p5_drain"] = {
            "rows_expected": N5, "rows_landed": drained5,
            "drain_s": round(drain5_s, 1), "drained_all": drained5 >= N5,
            "backlog_peak": backlog_peak,
            "compare_rate_per_min": round(drained5 / max(drain5_s / 60, 0.01), 1),
        }
        print(f"  flood drain: {drained5}/{N5} in {drain5_s:.0f}s "
              f"(peak backlog {backlog_peak}) "
              f"{'COMPLETE' if drained5 >= N5 else 'INCOMPLETE — rows lost or stuck'}")

    # P6 — heavy payloads: a realistic answer-desk shape (long source, longer answers)
    if "--heavy" in sys.argv:
        heavy_src = [{"id": "policy-long", "text": " ".join(
            f"Clause {i}: {t}" for i, t in enumerate([
                "The Helio Savings account pays 3.00% APY, compounded daily, on balances "
                "up to $250,000; balances above that earn 1.10% APY on the excess only.",
                "Outgoing domestic wire transfers cost $25 per transfer; incoming wires "
                "are free of charge regardless of origin bank.",
                "Overdraft protection is opt-in; the fee is $34 per item with a maximum "
                "of 3 charged items per business day.",
                "The standard daily ACH transfer limit is $10,000 for verified accounts "
                "and $2,500 for accounts verified fewer than 30 days ago.",
                "There are no monthly account fees on any personal savings product.",
                "Term deposits of 12 months pay 4.10% fixed; early withdrawal forfeits "
                "90 days of interest.",
                "Joint accounts require both holders to authorize wires above $5,000.",
                "Statements are issued monthly and retained for seven years.",
                "Debit card replacement costs $8; expedited shipping adds $25.",
                "International ATM withdrawals incur a 2% currency conversion charge.",
                "Cheque books are issued free once per year; additional books cost $15.",
                "Direct debits that fail due to insufficient funds incur a $12 dishonour fee.",
                "Account closure within 90 days of opening incurs a $30 early closure fee.",
                "Interest is calculated daily and credited on the first business day of "
                "each month.",
                "Dormant accounts with no transactions for 24 months are charged a $5 "
                "monthly inactivity fee after written notice.",
                "The maximum combined daily card spend is $7,500 unless a higher limit "
                "is approved in writing.",
                "Recurring transfers can be scheduled up to 12 months in advance.",
                "Disputed transactions must be reported within 60 days of the statement "
                "date to qualify for provisional credit.",
                "Provisional credit for eligible disputes is issued within 5 business days.",
                "Wire transfers initiated after 3pm local time are processed the next "
                "business day.",
                "The bank does not charge for balance enquiries at Helio-branded ATMs.",
                "Savings accounts may hold a maximum balance of $5,000,000.",
                "Interest rate changes are notified at least 30 days in advance in writing.",
                "A relationship manager is assigned to accounts holding above $500,000.",
            ]))}]   # 24 DISTINCT clauses (~350 words) — no duplication artifacts
        heavy_qs = [
            "Explain everything the policy says about wire transfers, including joint "
            "account rules and costs, in a full paragraph.",
            "Summarize all interest rates in the policy and when each applies.",
            "What are all the limits and fees a new customer should know? Be thorough.",
        ]
        print(f"\nP6 heavy payloads (long source, thorough answers, 6 seq + 8 at C=4)")

        def _fire_heavy(i: int) -> dict:
            t0 = time.time()
            body = {"model": "stress-heavy", "messages": [
                {"role": "system", "content": "You are a Helio Bank support agent. Answer "
                 "ONLY from this policy, thoroughly.\n\n" + heavy_src[0]["text"]},
                {"role": "user", "content": heavy_qs[i % len(heavy_qs)]}],
                "helmric": {"workflow": "grounded", "sources": heavy_src}}
            try:
                r = requests.post(f"{BASE}/v1/chat/completions", json=body, headers=HDRS, timeout=600)
                h = r.json().get("helmric", {}) if r.status_code == 200 else {}
                return {"ok": r.status_code == 200, "status": r.status_code,
                        "latency": time.time() - t0, "kind": "heavy",
                        "escalated": h.get("escalated"), "verified": h.get("verified")}
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "status": f"EXC:{type(e).__name__}",
                        "latency": time.time() - t0, "kind": "heavy"}

        p6_seq = [_fire_heavy(i) for i in range(6)]
        report["p6_sequential"] = _summ(p6_seq, "heavy-sequential")
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(_fire_heavy, i) for i in range(8)]
            p6c = [f.result() for f in as_completed(futs)]
        report["p6_concurrent"] = _summ(p6c, "heavy-concurrent-C4")
        esc = sum(1 for r in p6_seq + p6c if r.get("escalated"))
        ver = sum(1 for r in p6_seq + p6c if r.get("verified"))
        report["p6_behavior"] = {"verified": ver, "escalated": esc, "n": len(p6_seq) + len(p6c)}
        print(f"  behavior: verified={ver} escalated={esc} of {len(p6_seq) + len(p6c)} "
              f"(escalations on heavy grounded = verifier finding real unsupported "
              f"claims OR false positives — inspect the ledger)")

    # P4 — health probes across the whole run
    _probe_stop.set()
    probe_thread.join(timeout=10)
    hl = sorted(_health_samples)
    report["p4_health"] = {
        "probes": len(hl),
        "p50": round(_pctl(hl, 50), 2) if hl else None,
        "p95": round(_pctl(hl, 95), 2) if hl else None,
        "max": round(max(hl), 2) if hl else None,
        "over_1s": sum(1 for x in hl if x > 1.0),
        "timeouts": sum(1 for x in hl if x >= 30.0),
    }
    report["rss_mb"] = {"start": _rss_samples[0] if _rss_samples else None,
                       "max": max(_rss_samples) if _rss_samples else None}
    report["total_wall_min"] = round((time.time() - t_start) / 60, 1)

    print("\n" + "=" * 72)
    print("STRESS REPORT")
    print("=" * 72)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
