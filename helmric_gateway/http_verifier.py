"""HttpNliVerifier — grounded verification by the Helmric CLOUD, not a local model.

This is the desktop-product spine (the locked architecture): verification runs
only on Helmric's infrastructure, and a verdict counts as verified ONLY when its
Ed25519 receipt signature checks out. The green tick IS the signature check.

Flow per check():
    POST {platform}/api/v1/sdk/verify   (output + sources, Helmric API key)
    poll  GET /api/v1/sdk/audit/{id}/receipt  until the async NLI settles
    rebuild the receipt's canonical payload locally, verify the signature
    map the grounding verdict -> Verdict

Fail-closed by design, per the locked rules:
  - platform unreachable / timeout  -> unverified ("verification unavailable")
  - signature invalid               -> unverified ("not Helmric-attested")
  - nli failed/skipped              -> unverified
An absent verdict is never dressed as a pass; the chassis escalates instead.

Config:
  HELMRIC_VERIFY_URL      platform base (e.g. https://api.helmric... / local :8099)
  HELMRIC_PLATFORM_KEY    hk_live_... API key for /verify
  HELMRIC_PLATFORM_PUBKEY optional PIN: receipts must be signed by exactly this
                          key (hex). Unset = verify against the presented pubkey
                          (proves internal consistency; pin it for MITM defense).
"""
from __future__ import annotations

import hashlib
import json
import os
import time

import requests

from .contracts import Verdict


def _canonical_payload(receipt: dict) -> bytes:
    """Byte-for-byte reconstruction of the platform's signed payload
    (mirrors app/services/signing.py:_canonical_payload — versioned shape)."""
    pubkey = receipt.get("receipt_pubkey", "")
    doc = {
        "audit_id": str(receipt.get("audit_id", "")),
        "output_hash": receipt.get("output_hash", ""),
        "source_ids": sorted(receipt.get("source_ids") or []),
        "created_at": receipt.get("created_at", ""),
    }
    if pubkey:
        doc["key_id"] = hashlib.sha256(bytes.fromhex(pubkey)).hexdigest()[:16]
    if receipt.get("arrangement_id"):
        doc["payload_version"] = 2
        doc["arrangement_id"] = receipt["arrangement_id"]
    if receipt.get("identity_digest"):
        doc["payload_version"] = 3
        doc["baseline_id"] = receipt.get("baseline_id")
        doc["identity_digest"] = receipt["identity_digest"]
    return json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _signature_valid(receipt: dict, pinned_pubkey: str | None) -> tuple[bool, str]:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    sig = receipt.get("receipt_signature", "")
    pub = receipt.get("receipt_pubkey", "")
    if not sig or not pub:
        return False, "receipt carries no signature"
    if pinned_pubkey and pub.lower() != pinned_pubkey.lower():
        return False, "receipt signed by an UNEXPECTED key (pubkey pin mismatch)"
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub)).verify(
            bytes.fromhex(sig), _canonical_payload(receipt))
        return True, ""
    except Exception:
        return False, "receipt signature INVALID for its own payload"


class HttpNliVerifier:
    """Grounded verification via the Helmric platform's /verify. The shipped
    product carries NO local verification path — this class is it."""
    name = "nli-cloud"

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 timeout_s: float = 120.0, poll_s: float = 2.0):
        self._base = (base_url or os.environ.get("HELMRIC_VERIFY_URL", "")).rstrip("/")
        self._key = api_key or os.environ.get("HELMRIC_PLATFORM_KEY", "")
        self._pin = os.environ.get("HELMRIC_PLATFORM_PUBKEY", "").strip() or None
        self._timeout = timeout_s
        self._poll = poll_s
        if not self._base or not self._key:
            raise ValueError("HttpNliVerifier needs HELMRIC_VERIFY_URL and "
                             "HELMRIC_PLATFORM_KEY")
        self._hdr = {"Authorization": f"Bearer {self._key}",
                     "Content-Type": "application/json"}

    def check(self, output: str, ground_truth_signal) -> Verdict:
        if isinstance(ground_truth_signal, str):
            sources = [{"id": "src", "text": ground_truth_signal}]
        elif isinstance(ground_truth_signal, list):
            sources = [s if isinstance(s, dict) else {"id": f"src{i}", "text": str(s)}
                       for i, s in enumerate(ground_truth_signal)]
        else:
            sources = [{"id": "src", "text": str(ground_truth_signal)}]

        # -- submit -------------------------------------------------------------
        # The platform is a FIREWALL, not a neutral verdict service: when the org's
        # policy says "block", a flagged output returns 403 WITH the audit_id in the
        # error details. That 403 IS a verdict — recover the audit_id and read the
        # signed receipt like any other flagged result.
        try:
            r = requests.post(f"{self._base}/api/v1/sdk/verify", headers=self._hdr,
                              json={"output": output, "sources": sources,
                                    "model_provider": "helmric-gateway",
                                    "model_name": os.environ.get(
                                        "HELMRIC_LOCAL_MODEL", "local")},
                              timeout=60)
            if r.status_code == 403:
                details = ((r.json().get("error") or {}).get("details") or {})
                audit_id = str(details.get("audit_id", ""))
                if not audit_id:
                    return Verdict(verified=False, confidence=0.0,
                                   evidence="verification refused (403, no audit id)",
                                   verifier_name=self.name)
            else:
                r.raise_for_status()
                audit_id = str(r.json().get("audit_id", ""))
        except Exception as exc:  # noqa: BLE001 — fail closed, never fail open
            return Verdict(verified=False, confidence=0.0,
                           evidence=f"verification unavailable (submit): {exc}"[:160],
                           verifier_name=self.name)

        # -- poll the receipt until the async NLI settles ------------------------
        deadline = time.time() + self._timeout
        receipt: dict = {}
        while time.time() < deadline:
            try:
                rc = requests.get(
                    f"{self._base}/api/v1/sdk/audit/{audit_id}/receipt",
                    headers=self._hdr, timeout=30)
                rc.raise_for_status()
                receipt = rc.json()
                if receipt.get("nli_status") in ("complete", "skipped", "failed"):
                    break
            except Exception:  # noqa: BLE001 — transient poll errors: keep trying
                pass
            time.sleep(self._poll)
        else:
            return Verdict(verified=False, confidence=0.0,
                           evidence="verification unavailable (timed out waiting "
                                    "for the cloud verdict)",
                           verifier_name=self.name)

        if receipt.get("nli_status") != "complete":
            return Verdict(verified=False, confidence=0.0,
                           evidence=f"cloud verification {receipt.get('nli_status')} "
                                    f"— not blessed", verifier_name=self.name)

        # -- the green tick IS the signature check --------------------------------
        ok, why = _signature_valid(receipt, self._pin)
        if not ok:
            return Verdict(verified=False, confidence=0.0,
                           evidence=f"verdict rejected: {why}", verifier_name=self.name)

        # -- map the grounding verdict --------------------------------------------
        summary = receipt.get("nli_summary") or {}
        flagged = int(summary.get("contradicted") or 0) + int(summary.get("unsupported") or 0)
        if flagged:
            detail = ""
            nli = receipt.get("nli_result") or {}
            worst = (nli.get("contradicted") or []) + (nli.get("unsupported") or [])
            if worst:
                w = max(worst, key=lambda x: float(x.get("confidence", 0)))
                detail = f": {str(w.get('sentence', ''))[:100]!r}"
                reason = str(w.get("reason", "") or "")
                if reason:
                    detail += f" ({reason[:60]})"
            return Verdict(verified=False,
                           confidence=1.0,
                           evidence=f"unsupported by source{detail}",
                           verifier_name=self.name)
        return Verdict(verified=True, confidence=1.0,
                       evidence="every claim supported — Helmric-attested "
                                f"(audit {audit_id[:8]})",
                       verifier_name=self.name)
