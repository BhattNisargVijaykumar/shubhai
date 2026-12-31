"""Security utilities: HMAC verification, API key check, rate limiting, sanitization."""

from collections import deque
import hashlib
import hmac
import threading
import time


def mask_phone(phone: str | None) -> str:
    """Partially mask a phone number for safe logging (e.g., '****1234')."""
    if not phone:
        return "****"
    digits = phone.strip()
    if len(digits) <= 4:
        return "****"
    return f"****{digits[-4:]}"


def verify_secret_match(provided: str | None, expected: str) -> bool:
    """Constant-time comparison for tokens and API keys."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def verify_meta_signature(
    raw_body: bytes, signature_header: str | None, app_secret: str
) -> bool:
    """Verify Meta's X-Hub-Signature-256 header using HMAC-SHA256."""
    if not signature_header or not app_secret:
        return False
    if not signature_header.startswith("sha256="):
        return False

    expected_digest = hmac.new(
        key=app_secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).hexdigest()
    expected_header = f"sha256={expected_digest}"

    return hmac.compare_digest(
        signature_header.encode("utf-8"),
        expected_header.encode("utf-8"),
    )


def sanitize_user_text(text: str, max_length: int = 1000) -> str:
    """Strip unsafe control characters (preserving Unicode scripts) and enforce max length."""
    if not isinstance(text, str):
        return ""

    # Remove null bytes and non-printable ASCII control chars except newline and tab.
    cleaned_chars = [
        ch
        for ch in text
        if ch in ("\n", "\t") or ord(ch) >= 32 and ord(ch) != 127
    ]
    cleaned = "".join(cleaned_chars).strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip()
    return cleaned


class InMemoryRateLimiter:
    """Thread-safe sliding-window per-phone rate limiter."""

    def __init__(self, max_requests: int = 15, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}
        self._last_cleanup = time.monotonic()

    def is_allowed(self, key: str) -> bool:
        """Return True if the request for `key` is within the allowed rate limit."""
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            # Periodically drop inactive keys to prevent unbounded memory growth.
            if now - self._last_cleanup > self.window_seconds * 2:
                self._cleanup_locked(cutoff)
                self._last_cleanup = now

            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                return False

            bucket.append(now)
            return True

    def _cleanup_locked(self, cutoff: float) -> None:
        stale_keys = [
            key for key, bucket in self._buckets.items() if not bucket or bucket[-1] <= cutoff
        ]
        for key in stale_keys:
            del self._buckets[key]

    def reset(self) -> None:
        """Clear all recorded rate-limit buckets (useful in tests)."""
        with self._lock:
            self._buckets.clear()
