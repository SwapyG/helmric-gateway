"""The report — the artifact the customer actually buys.

One page: what you spent, what you would have spent, what was verified, what
escalated and why, and an honest-notes section that states the estimate's limits
and the verifier's field of view. The honesty section is not decoration; it is
the difference between this report and a marketing page.
"""
from __future__ import annotations

from typing import Any


def _pct(n: float, d: float) -> str:
    return f"{(n / d * 100):.0f}%" if d else "n/a"


def _usd(x: float) -> str:
    return f"${x:,.4f}" if x < 100 else f"${x:,.2f}"


def render_markdown(roll: dict[str, Any], days: float = 30.0) -> str:
    live = roll.get("live") or {}
    shadow = roll.get("shadow") or {}
    lines: list[str] = []
    a = lines.append

    a(f"# Helmric Gateway — savings and trust report (last {days:g} days)\n")

    n = live.get("n") or 0
    if n:
        cost = live.get("cost") or 0.0
        base = live.get("baseline") or 0.0
        saved = max(base - cost, 0.0)
        a("## Live traffic (served by verified routing)\n")
        a(f"- requests: **{n}** · served locally: **{live.get('served_local') or 0}** "
          f"({_pct(live.get('served_local') or 0, n)}) · escalated to frontier: "
          f"**{live.get('escalations') or 0}**")
        a(f"- actual spend: **{_usd(cost)}** · estimated all-frontier baseline: "
          f"**{_usd(base)}** · saved: **{_usd(saved)} ({_pct(saved, base)})**")
        ck = live.get("checkable_n") or 0
        a(f"- verification: {ck} of {n} requests were checkable; "
          f"**{live.get('verified_n') or 0} of {ck} verified** "
          f"({_pct(live.get('verified_n') or 0, ck)}); the rest escalated "
          f"and shipped with the frontier's answer\n")
        by_wf = roll.get("by_workflow") or []
        if by_wf:
            a("| workflow | requests | spend | baseline | escalations |")
            a("|---|---|---|---|---|")
            for w in by_wf:
                a(f"| {w['workflow']} | {w['n']} | {_usd(w['cost'])} | "
                  f"{_usd(w['baseline'])} | {w['esc'] or 0} |")
            a("")

    sn = shadow.get("n") or 0
    if sn:
        a("## Shadow traffic (your frontier served; we measured the alternative)\n")
        compared = shadow.get("compared_n") or 0
        passed = shadow.get("local_pass_n") or 0
        a(f"- requests observed: **{sn}** · frontier spend: **{_usd(shadow.get('spend') or 0)}**")
        a(f"- comparable requests (a verifier exists): {compared}; the local model's "
          f"answer passed verification on **{passed}** ({_pct(passed, compared)})")
        a(f"- avoidable spend in this window: **{_usd(shadow.get('avoidable') or 0)}** "
          f"(what verified local routing would not have sent to the frontier)\n")

    esc = roll.get("top_escalations") or []
    if esc:
        a("## What the verifier caught (top escalation reasons)\n")
        for e in esc:
            a(f"- {e['n']}× {e['evidence'] or 'unverified output'}")
        a("")
        a("Every escalation is a cheap-model failure that did NOT reach your users.\n")

    a("## Honest notes (read these)\n")
    a("- The all-frontier baseline is an **estimate**: your frontier model priced on the "
      "same workload. It may have produced a longer or shorter answer than the local model.")
    a("- \"Verified\" means the answer passed this workflow's specific check: grounded = "
      "every claim supported by YOUR declared sources; coding = YOUR provided tests passed. "
      "It never means \"correct in general\", and the correctness of the sources themselves "
      "is not checked.")
    a("- Requests with no declared workflow go straight to the frontier at full price. The "
      "gateway does not route to a cheap model unless a verifier stands behind the switch.")
    a("- A silent (unescalated) request means nothing moved within what the verifier "
      "watches. It is not evidence that nothing moved.")
    a(f"\n_Ledger: {roll.get('db_path', '')} · every request signed Ed25519; "
      f"verify offline against the gateway public key._")
    return "\n".join(lines)
