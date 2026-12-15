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
