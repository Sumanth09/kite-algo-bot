"""One-time daily Kite login helper.

Kite access tokens expire every morning. Run this script once after market
login to exchange a request_token for an access_token and print it so you can
paste it into ``.env`` (KITE_ACCESS_TOKEN).

Usage:
    python -m broker.auth_kite
"""
from __future__ import annotations

import os
import sys

from dotenv import load_dotenv

from utils.logger import get_logger

logger = get_logger("auth_kite")


def main() -> int:
    load_dotenv()
    api_key = os.getenv("KITE_API_KEY", "")
    api_secret = os.getenv("KITE_API_SECRET", "")
    if not api_key or not api_secret:
        logger.error("Set KITE_API_KEY and KITE_API_SECRET in .env first.")
        return 1

    try:
        from kiteconnect import KiteConnect
    except ImportError:
        logger.error("kiteconnect not installed. Run: pip install kiteconnect")
        return 1

    kite = KiteConnect(api_key=api_key)
    print("\n1. Open this URL, log in, and copy the request_token from the redirect:")
    print("   ", kite.login_url())
    request_token = input("\n2. Paste request_token here: ").strip()

    try:
        data = kite.generate_session(request_token, api_secret=api_secret)
    except Exception as exc:  # noqa: BLE001
        logger.error("Session generation failed: %s", exc)
        return 1

    token = data["access_token"]
    print("\nAccess token generated. Add this line to your .env:\n")
    print(f"KITE_ACCESS_TOKEN={token}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
