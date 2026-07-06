"""CLI:  python -m helmric_gateway serve|report|pubkey"""
from __future__ import annotations

import sys
import time


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        import uvicorn
        from .server import app
        port = int(next((a.split("=")[1] for a in sys.argv[2:] if a.startswith("--port=")), "8200"))
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
        return 0
    if cmd == "report":
        from . import ledger, report
        days = float(next((a.split("=")[1] for a in sys.argv[2:] if a.startswith("--days=")), "30"))
        print(report.render_markdown(ledger.rollup(since_ts=time.time() - days * 86400), days=days))
        return 0
    if cmd == "pubkey":
        from . import signing
        print(signing.public_key_hex())
        return 0
    print("usage: python -m helmric_gateway [serve [--port=8200] | report [--days=30] | pubkey]")
    return 1


if __name__ == "__main__":
    sys.exit(main())
