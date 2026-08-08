import os
import logging
import json
import hashlib
from fastapi import Request
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.util import get_remote_address

logger = logging.getLogger(__name__)

DEFAULT_STORAGE = "memory://"
REDIS_TIMEOUT = 1
APP_ENV = os.getenv("APP_ENV", "development").lower()
ALLOW_GUEST_MODE = os.getenv("ALLOW_GUEST_MODE", "false").lower() == "true"
ALLOW_LOCAL_GUEST_HEADER = os.getenv("ALLOW_LOCAL_GUEST_HEADER", "true").lower() == "true"

def _get_key(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]
            return f"jwt:{token_hash}"

    try:
        # Use session_id for granularity if the body was already cached by a middleware
        body = request.state.__dict__.get("_body")
        if body:
            data = json.loads(body)
            if session_id := data.get("session_id", "").strip():
                return session_id
    except Exception:
        pass

    # The guest header is easily spoofable; we only use it in local guest mode.
    guest_allowed = ALLOW_GUEST_MODE and ALLOW_LOCAL_GUEST_HEADER and APP_ENV != "production"
    if guest_allowed:
        guest_id = (request.headers.get("x-local-guest-id") or "").strip()
        if guest_id.startswith("guest_"):
            return f"guest:{guest_id}"

    return get_remote_address(request)

def _resolve_storage_uri() -> str:
    # WHY (Bug #5): this used to check Redis exactly once, at import time.
    # If Redis wasn't ready yet at that specific instant (a boot-order
    # race - e.g. depends_on:service_healthy flakiness), the worker
    # permanently fell back to memory:// for its entire lifetime, never
    # retrying even once Redis came up seconds later. Since slowapi/limits
    # picks the storage backend once at Limiter() construction and doesn't
    # support hot-swapping it, the fix is to retry briefly here rather
    # than give up on the first failure - a few hundred ms of extra
    # startup time is cheap insurance against silently doubling
    # WEB_CONCURRENCY-many rate limits for the rest of the process's life.
    # (Once RedisStorage is actually selected, redis-py's own connection
    # pool auto-reconnects on later transient Redis outages - this retry
    # only needs to cover the one-time startup decision.)
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        return DEFAULT_STORAGE
    import time
    import redis
    attempts = max(1, int(os.getenv("REDIS_LIMITER_RETRY_ATTEMPTS", "3")))
    backoff_seconds = float(os.getenv("REDIS_LIMITER_RETRY_BACKOFF", "1"))
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            client = redis.Redis.from_url(redis_url, socket_connect_timeout=REDIS_TIMEOUT, socket_timeout=REDIS_TIMEOUT)
            client.ping()
            logger.info("Rate limit storage: Redis")
            return redis_url
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                logger.warning(f"Redis not ready for rate limiting (attempt {attempt}/{attempts}): {exc}")
                time.sleep(backoff_seconds)
    logger.warning(f"Redis unavailable for rate limiting after {attempts} attempts, falling back to memory: {last_exc}")
    return DEFAULT_STORAGE

_storage_uri = _resolve_storage_uri()
limiter = Limiter(key_func=_get_key, storage_uri=_storage_uri)

# WHY (Bug, follow-up to the earlier retry fix): the retry above closes the
# boot-race, but if Redis is STILL unreachable after all retries, the
# worker silently runs on memory:// for its whole life. In multi-worker
# mode, slowapi/limits keeps a SEPARATE in-memory counter per worker
# process, so the effective aggregate limit becomes WEB_CONCURRENCY times
# looser than configured (e.g. 2 workers -> /api/ask's "500/day" becomes
# 1000/day in practice) - directly defeating LLM cost control.
#
# Crashing the process on this (as a first instinct suggests) was
# considered and rejected: it trades a *partial* degradation (slightly
# looser cost ceiling, product still works) for a *complete* one (product
# fully down for every tenant) for as long as Redis stays unreachable -
# worse for a B2B product positioned on reliability. Instead:
#  1. scaled_limit() below divides each configured limit by WEB_CONCURRENCY
#     when degraded, so N workers x (limit/N) ~= the originally intended
#     aggregate ceiling - directly fixes the cost-control concern without
#     an outage.
#  2. IS_DEGRADED is surfaced on /health (see routes.py) so this is loud
#     and actionable (alerting, ops dashboards) instead of a log line that
#     can go unnoticed.
WEB_CONCURRENCY = max(1, int(os.getenv("WEB_CONCURRENCY", "1") or "1"))
IS_DEGRADED = bool(os.getenv("REDIS_URL", "").strip()) and _storage_uri == DEFAULT_STORAGE

if IS_DEGRADED and WEB_CONCURRENCY > 1:
    logger.warning(
        f"[LIMITER] Running degraded on memory:// with WEB_CONCURRENCY="
        f"{WEB_CONCURRENCY} - rate limits below are being scaled down "
        f"accordingly to keep the aggregate ceiling intact."
    )


def scaled_limit(spec: str) -> str:
    """Return `spec` unchanged in the normal case. When degraded to
    memory:// storage with more than one worker, divide each numeric limit
    in `spec` by WEB_CONCURRENCY (floored, minimum 1 per clause) so that
    WEB_CONCURRENCY independent per-worker counters still add up to
    roughly the originally configured aggregate limit."""
    if not (IS_DEGRADED and WEB_CONCURRENCY > 1):
        return spec
    import re as _re
    def _scale_clause(m):
        count = max(1, int(m.group(1)) // WEB_CONCURRENCY)
        return f"{count}/{m.group(2)}"
    return _re.sub(r"(\d+)/(\w+)", _scale_clause, spec)

async def rate_limit_handler(request: Request, exc: Exception) -> JSONResponse:
    # WHY: this handler is now async so we can `await` the async track() call.
    # Previously, track() (async) was called without await → coroutine was
    # garbage-collected → rate-limit events were silently lost from tracking.
    from src.monitoring.tracker import track
    try:
        await track("rate_limit", detail=request.client.host if request.client else "unknown")
    except Exception:
        pass
    return JSONResponse(
        status_code=429,
        content={"error": "Too many requests. Please wait.", "blocked": True, "block_type": "rate_limit"},
    )
