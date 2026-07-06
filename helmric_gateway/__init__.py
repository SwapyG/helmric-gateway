"""Helmric Gateway — OpenAI-compatible endpoint with verified model routing inside.

Point your OpenAI SDK's base_url here. Cheap local model first, deterministic
verification, escalate to the frontier only on failure. Every request ledgered
and signed. Cost falls out; the record is the evidence.
"""
__version__ = "0.1.0"
