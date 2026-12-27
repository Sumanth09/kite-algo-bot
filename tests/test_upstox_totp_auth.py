import base64

from broker import auth_upstox


def test_totp_matches_rfc6238_sha1_vector():
    seed = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    assert auth_upstox.generate_totp(seed, at_time=59) == "287082"


def test_exchange_totp_token_posts_expected_fields(monkeypatch):
    seed = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    monkeypatch.setenv("UPSTOX_API_KEY", "test-client")
    monkeypatch.setenv("UPSTOX_TOTP_SECRET", seed)
    monkeypatch.setenv("UPSTOX_PIN", "123456")
    seen = {}

    class Response:
        ok = True
        def json(self):
            return {"access_token": "test-access-token"}

    def fake_post(url, **kwargs):
        seen["url"] = url
        seen.update(kwargs)
        return Response()

    monkeypatch.setattr(auth_upstox.requests, "post", fake_post)
    result = auth_upstox.exchange_totp_token()
    assert result["access_token"] == "test-access-token"
    assert seen["url"].endswith("/v2/totp-login/authorization/token")
    assert seen["headers"]["x-api-key"] == "test-client"
    assert len(seen["json"]["totp"]) == 6
    assert seen["json"]["pin"] == "123456"
