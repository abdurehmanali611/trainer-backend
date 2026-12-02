"""Signed server-to-server client for the gym platform's link API.

Signing is exactly the gym spec (section 8.3): headers X-Link-Timestamp (unix
seconds) and X-Link-Signature, the hex HMAC-SHA256 of
    "<timestamp>\n<METHOD>\n<path?query>\n<sha256(body) hex>"
keyed with the shared secret. The secret lives only in this server's environment
(GYM_LINK_SECRET); it is never sent to the app.
"""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode, urlsplit

import requests
from django.conf import settings


class LinkUnavailable(Exception):
    """The gym backend is not configured or can not be reached."""


class LinkError(Exception):
    """The gym backend answered with an error status."""

    def __init__(self, status: int, body: dict):
        self.status = status
        self.body = body if isinstance(body, dict) else {}
        self.code = self.body.get("code", "")
        super().__init__(self.detail)

    @property
    def detail(self) -> str:
        d = self.body.get("detail")
        if isinstance(d, str) and d:
            return d
        parts = [str(v[0] if isinstance(v, list) and v else v) for v in self.body.values()]
        return " ".join(parts) or f"The gym system answered {self.status}."


def sign(secret: str, timestamp: str, method: str, path: str, body: bytes) -> str:
    msg = "\n".join([timestamp, method.upper(), path, hashlib.sha256(body).hexdigest()])
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def link_request(method: str, path: str, *, params: dict | None = None, body: dict | None = None):
    """Send one signed request. `path` is relative to /api/link/, e.g. 'events/'."""
    base = (settings.GYM_LINK_URL or "").rstrip("/")
    secret = settings.GYM_LINK_SECRET
    if not base or not secret:
        raise LinkUnavailable("The gym link is not configured on this server.")
    url = f"{base}/api/link/{path.lstrip('/')}"
    if params:
        url += "?" + urlencode({k: v for k, v in params.items() if v not in (None, "")})
    parts = urlsplit(url)
    signed_path = parts.path + (f"?{parts.query}" if parts.query else "")
    raw = json.dumps(body, separators=(",", ":")).encode() if body is not None else b""
    ts = str(int(time.time()))
    headers = {
        "X-Link-Timestamp": ts,
        "X-Link-Signature": sign(secret, ts, method, signed_path, raw),
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        res = requests.request(
            method.upper(), url, data=raw if body is not None else None, headers=headers,
            timeout=settings.GYM_LINK_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise LinkUnavailable("The gym system can not be reached right now.") from exc
    if res.status_code == 204 or not res.content:
        data = {}
    else:
        try:
            data = res.json()
        except ValueError:
            data = {}
    if res.status_code in (401, 403) and not data.get("code"):
        raise LinkUnavailable("The gym link is not authorised. Check the shared secret.")
    if res.status_code >= 500:
        raise LinkUnavailable("The gym system had a problem. Try again later.")
    if res.status_code >= 400:
        raise LinkError(res.status_code, data)
    return data
