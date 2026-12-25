import secrets
import threading
import time
from collections import defaultdict, deque
from fastapi import HTTPException, Request, status
from app.core.config import settings

# shortcut: in-memory per-process limiter, use Redis/proxy limits across multiple workers
_RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_RATE_LOCK = threading.Lock()


def require_api_key(request: Request) -> str:
    """Enforces APP_API_KEY when configured; returns the active owner_id."""
    expected = settings.APP_API_KEY
    if not expected:
        return "default_user"

    auth_header = request.headers.get("Authorization", "")
    token = request.headers.get("X-API-Key", "").strip()
    if not token and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()

    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return "default_user"


def check_rate_limit(request: Request, bucket: str, limit: int, window_seconds: int = 60) -> None:
    """Rejects callers exceeding `limit` requests per `window_seconds` for a client IP."""
    if limit <= 0:
        return
    client_ip = request.client.host if request.client else "unknown"
    key = f"{bucket}:{client_ip}"
    now = time.monotonic()
    cutoff = now - window_seconds

    with _RATE_LOCK:
        hits = _RATE_BUCKETS[key]
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= limit:
            retry_after = max(1, int(hits[0] + window_seconds - now))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Please try again shortly.",
                headers={"Retry-After": str(retry_after)},
            )
        hits.append(now)


def reset_rate_limits() -> None:
    """Clears in-memory rate-limit counters (used by tests)."""
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()
