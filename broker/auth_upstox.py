"""Upstox OAuth helpers."""
from __future__ import annotations
import os
import secrets
from urllib.parse import urlencode
import requests

def authorization_url(state: str) -> str:
    client_id=os.getenv("UPSTOX_API_KEY","").strip()
    redirect=os.getenv("UPSTOX_REDIRECT_URI","").strip()
    if not client_id or not redirect:
        raise ValueError("Set UPSTOX_API_KEY and UPSTOX_REDIRECT_URI in Bot-Hosting environment variables.")
    return "https://api.upstox.com/v2/login/authorization/dialog?"+urlencode({
        "response_type":"code","client_id":client_id,"redirect_uri":redirect,"state":state})

def exchange_code(code: str, expected_state: str, received_state: str) -> dict:
    if not expected_state or not secrets.compare_digest(expected_state, received_state or ""):
        raise ValueError("OAuth state validation failed. Start login again.")
    client_id=os.getenv("UPSTOX_API_KEY","").strip()
    secret=os.getenv("UPSTOX_API_SECRET","").strip()
    redirect=os.getenv("UPSTOX_REDIRECT_URI","").strip()
    if not all((client_id,secret,redirect)):
        raise ValueError("Set UPSTOX_API_KEY, UPSTOX_API_SECRET and UPSTOX_REDIRECT_URI in Bot-Hosting.")
    r=requests.post("https://api.upstox.com/v2/login/authorization/token",
        headers={"Accept":"application/json","Content-Type":"application/x-www-form-urlencoded"},
        data={"code":code,"client_id":client_id,"client_secret":secret,
              "redirect_uri":redirect,"grant_type":"authorization_code"},timeout=20)
    r.raise_for_status()
    payload=r.json()
    if not payload.get("access_token"):
        raise ValueError("Upstox did not return an access token.")
    return payload


def generate_totp(secret: str, at_time: float | None = None) -> str:
    """Generate a six-digit RFC 6238 TOTP from a Base32 seed."""
    import base64, hashlib, hmac, struct, time
    cleaned = "".join(str(secret or "").replace(" ", "").replace("-", "").upper().split())
    if not cleaned:
        raise ValueError("UPSTOX_TOTP_SECRET is not configured.")
    try:
        key = base64.b32decode(cleaned + "=" * ((8 - len(cleaned) % 8) % 8), casefold=True)
    except Exception as exc:
        raise ValueError("UPSTOX_TOTP_SECRET is not a valid Base32 seed.") from exc
    counter = int((time.time() if at_time is None else at_time) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7fffffff) % 1_000_000
    return f"{number:06d}"


def exchange_totp_token() -> dict:
    """Exchange current TOTP + PIN for an Upstox access token."""
    client_id = os.getenv("UPSTOX_API_KEY", "").strip()
    totp_secret = os.getenv("UPSTOX_TOTP_SECRET", "").strip()
    pin = os.getenv("UPSTOX_PIN", "").strip()
    if not all((client_id, totp_secret, pin)):
        raise ValueError("Automatic Upstox login needs UPSTOX_API_KEY, UPSTOX_TOTP_SECRET and UPSTOX_PIN.")
    if not (pin.isdigit() and len(pin) == 6):
        raise ValueError("UPSTOX_PIN must be the six-digit Upstox PIN.")
    r = requests.post("https://api.upstox.com/v2/totp-login/authorization/token",
        headers={"Accept": "application/json", "Content-Type": "application/json", "x-api-key": client_id},
        json={"totp": generate_totp(totp_secret), "pin": pin}, timeout=20)
    if not r.ok:
        raise RuntimeError(f"Upstox TOTP token request failed (HTTP {r.status_code}).")
    payload = r.json()
    if not payload.get("access_token"):
        raise RuntimeError("Upstox TOTP login response did not contain an access token.")
    return payload
