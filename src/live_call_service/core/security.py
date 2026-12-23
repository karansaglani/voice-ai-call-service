"""Security primitives: input validation, escaping, auth, Twilio HMAC, and rate limiting."""

import base64
from collections import deque
import hashlib
import hmac
import html
import re
import threading
import time
from typing import Deque, Dict, Mapping, Optional
from urllib.parse import urlparse

_CALL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SIP_USER_RE = re.compile(r"^[A-Za-z0-9+._-]{1,64}$")
_SIP_URI_RE = re.compile(r"^sips?:[A-Za-z0-9._:+-]+@[A-Za-z0-9.-]+(?::\d{1,5})?$")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def validate_call_id(call_id: str) -> str:
    """Validate call_id against strict charset/length rules (blocks CRLF/XML/log injection)."""
    value = (call_id or "").strip()
    if not _CALL_ID_RE.fullmatch(value):
        raise ValueError("Invalid call_id format")
    return value


def validate_sip_user(value: str) -> str:
    """Validate caller phone/SIP user segment."""
    cleaned = (value or "").strip()
    if not _SIP_USER_RE.fullmatch(cleaned):
        raise ValueError("Invalid caller identifier")
    return cleaned


def validate_sip_uri(uri: str) -> str:
    """Validate a SIP/SIPS URI without CRLF, whitespace, or XML characters."""
    cleaned = (uri or "").strip()
    if not _SIP_URI_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid SIP URI: {cleaned!r}")
    return cleaned


def validate_ws_url(url: str, allow_insecure_localhost: bool = True) -> str:
    """Enforce encrypted wss:// media streams (allowing ws:// only for local dev)."""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if not parsed.hostname or any(ch in cleaned for ch in ("\r", "\n", "\x00", '"', "'", "<", ">")):
        raise ValueError("Invalid ws_url")
    if parsed.scheme == "wss":
        return cleaned
    if allow_insecure_localhost and parsed.scheme == "ws" and parsed.hostname in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError("ws_url must use wss:// (ws:// is allowed only on localhost)")


def sanitize_sip_header_value(value: str, max_len: int = 256) -> str:
    """Reject CRLF/control chars and cap length to prevent SIP header injection."""
    text = str(value or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("SIP header value contains control characters")
    if len(text) > max_len:
        raise ValueError("SIP header value exceeds maximum length")
    return text


def escape_xml(value: str) -> str:
    """Escape text/attribute values safely for TwiML/XML responses."""
    return html.escape(str(value or ""), quote=True)


def verify_api_key(auth_header: Optional[str], api_key_header: Optional[str], expected_key: str) -> bool:
    """Constant-time verification against either Authorization: Bearer or X-API-Key."""
    if not expected_key:
        return False
    candidate = ""
    if auth_header and auth_header.lower().startswith("bearer "):
        candidate = auth_header[7:].strip()
    elif api_key_header:
        candidate = api_key_header.strip()
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected_key.encode("utf-8"))


def verify_twilio_signature(
    url: str,
    params: Mapping[str, str],
    signature_header: Optional[str],
    auth_token: str,
) -> bool:
    """Verify Twilio X-Twilio-Signature (HMAC-SHA1 base64) in constant time."""
    if not signature_header or not auth_token:
        return False
    data = url + "".join(f"{k}{params[k]}" for k in sorted(params.keys()))
    digest = hmac.new(auth_token.encode("utf-8"), data.encode("utf-8"), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature_header.strip())


class SlidingWindowRateLimiter:
    """Thread-safe per-key sliding-window rate limiter (e.g., per client IP)."""

    def __init__(self, max_requests: int = 120, window_secs: float = 60.0) -> None:
        self.max_requests = max(1, max_requests)
        self.window_secs = max(1.0, window_secs)
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_secs
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                return False
            bucket.append(now)
            # Opportunistically prune empty/stale keys to keep memory bounded.
            if len(self._buckets) > 4096:
                stale = [k for k, q in self._buckets.items() if not q or q[-1] <= cutoff]
                for k in stale:
                    del self._buckets[k]
            return True
