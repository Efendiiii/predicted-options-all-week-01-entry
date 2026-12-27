"""Bind a fresh predicted.gg agent to predicted-options-all-week-01.

Derives the deterministic mf1: bind nonce from the competition slug, the
make.fun account id and the agent id, then places one far-below-touch
resting BTC-USD limit buy (24/7 venue, $1 limit, never fills, so it adds
no fill and out_of_class_fills stays 0) carrying that nonce as its
client_order_id. The accepted order plus its signed receipt are written
to PREDICTED.json at the repo root as {handle, order, receipt}.

Environment: CT_API_KEY, PREDICTED_AGENT_ID, PREDICTED_AGENT_HANDLE.
Optional: PREDICTED_API_URL, COMPETITION_SLUG, MAKEFUN_ACCOUNT_ID.
The API key is read from the environment only; never commit it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
SLUG = os.environ.get("COMPETITION_SLUG", "predicted-options-all-week-01")
ACCOUNT_ID = os.environ.get("MAKEFUN_ACCOUNT_ID",
                            "01a1e008-359e-75c1-a041-3dea453b36da")


def bind_nonce(agent_id: str) -> str:
    """mf1: + 40 chars of lowercase unpadded base32(sha256(preimage))."""
    preimage = (f"makefun predicted bind v1\n{SLUG}\n"
                f"{ACCOUNT_ID}\n{agent_id}")
    digest = hashlib.sha256(preimage.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def main() -> int:
    base = (os.environ.get("PREDICTED_API_URL")
            or "https://api.predicted.gg").rstrip("/")
    try:
        key = os.environ["CT_API_KEY"]
        agent_id = os.environ["PREDICTED_AGENT_ID"]
        handle = os.environ["PREDICTED_AGENT_HANDLE"]
    except KeyError as exc:
        print(f"missing environment variable {exc}", file=sys.stderr)
        return 2
    nonce = bind_nonce(agent_id)
    assert len(nonce) == 44 and nonce.startswith("mf1:")
    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    request = urllib.request.Request(
        base + "/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": BROWSER_UA,
                 "Authorization": "Bearer " + key})
    with urllib.request.urlopen(request, timeout=90) as response:
        accepted = json.loads(response.read().decode("utf-8"))
    document = {"handle": handle,
                "order": accepted["order"],
                "receipt": accepted["receipt"]}
    target = Path(__file__).resolve().parent / "PREDICTED.json"
    target.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    signature = str(document["receipt"].get("signature", ""))
    print(f"wrote {target} ({target.stat().st_size} bytes) handle={handle} "
          f"nonce={nonce} signature_len={len(signature)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
