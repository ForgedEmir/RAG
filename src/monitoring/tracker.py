import os
import logging
import asyncio
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from collections import deque

logger = logging.getLogger(__name__)

SUPABASE_URL       = os.getenv("SUPABASE_URL")
SUPABASE_KEY       = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")
INJECTION_TYPES    = ("injection_regex", "injection_lakera")
SPIKE_THRESHOLD    = 10
SPIKE_WINDOW_MIN   = 5
MAX_DETAIL_LEN     = 500
HISTORY_LIMIT      = 10
STATS_LATENCY_LIMIT = 100
STATS_EVENTS_LIMIT  = 200
TRACKING_ENABLED    = os.getenv("TRACKING_ENABLED", "true").lower() != "false"
TRACE_CONTEXT_TTL_SECONDS = max(60, int(os.getenv("TRACE_CONTEXT_TTL_SECONDS", "7200")))
TRACE_CONTEXT_MAX_SIZE = max(200, int(os.getenv("TRACE_CONTEXT_MAX_SIZE", "5000")))
FEEDBACK_EVENTS_BUFFER_SIZE = max(100, int(os.getenv("FEEDBACK_EVENTS_BUFFER_SIZE", "500")))

_client      = None
_client_lock = asyncio.Lock()
_trace_context: dict[str, dict] = {}
_trace_lock = asyncio.Lock()
_feedback_events: deque = deque(maxlen=FEEDBACK_EVENTS_BUFFER_SIZE)
_feedback_lock = asyncio.Lock()

# WHY (Bug #4): _trace_context was process-local only. With WEB_CONCURRENCY
# workers, a trace registered by the worker that answered /api/ask is
# invisible to whichever worker later handles the feedback vote - roughly
# 1/N of votes hit get_trace_context() and get {} back, which made the
# ownership check in routes.py silently no-op (empty trace_owner short-
# circuits the `if trace_owner and ...` check). Backing this with Redis
# (same TTL as today's in-memory pruning) closes that gap; the in-memory
# dict is kept as a fast same-worker cache, Redis is the shared fallback.
_REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
_redis = None
_redis_lock = asyncio.Lock()


async def _get_redis():
    global _redis
    if _redis is not None:
        return _redis
    async with _redis_lock:
        if _redis is None:
            try:
                from redis import asyncio as aioredis
                _redis = aioredis.Redis.from_url(
                    _REDIS_URL, decode_responses=True,
                    socket_connect_timeout=5, socket_timeout=5,
                )
                await _redis.ping()
            except Exception as e:
                logger.warning(f"[TRACE] Redis unavailable: {e}")
                _redis = None
    return _redis

async def _get_client():
    global _client
    if _client is not None:
        return _client
    async with _client_lock:
        if _client is None and SUPABASE_URL and SUPABASE_KEY:
            from supabase import create_async_client
            # supabase-py v2 : create_async_client must be awaited
            _client = await create_async_client(SUPABASE_URL, SUPABASE_KEY)
    return _client

async def track(event_type: str, detail: str = "", latency_ms: Optional[int] = None) -> None:
    if not TRACKING_ENABLED:
        return
    client = await _get_client()
    if not client:
        return
    try:
        data = {"type": event_type, "detail": detail[:MAX_DETAIL_LEN]}
        if latency_ms is not None:
            data["latency_ms"] = latency_ms
        await client.table("events").insert(data).execute()
        if event_type in INJECTION_TYPES:
            await _check_injection_spike(client)
    except Exception as e:
        logger.warning(f"[MONITORING] Supabase: {e}")


async def _prune_trace_context(now_ts: float) -> None:
    cutoff = now_ts - TRACE_CONTEXT_TTL_SECONDS
    stale_keys = [
        trace_id for trace_id, payload in _trace_context.items()
        if payload.get("_ts", 0.0) < cutoff
    ]
    for trace_id in stale_keys:
        _trace_context.pop(trace_id, None)

    overflow = len(_trace_context) - TRACE_CONTEXT_MAX_SIZE
    if overflow > 0:
        oldest = sorted(_trace_context.items(), key=lambda item: item[1].get("_ts", 0.0))[:overflow]
        for trace_id, _ in oldest:
            _trace_context.pop(trace_id, None)


async def register_trace_context(
    trace_id: str,
    question: str,
    answer: str,
    session_id: str = "",
    user_id: str = "",
    langfuse_trace_id: str = None,
) -> None:
    if not trace_id:
        return

    now_ts = datetime.now(timezone.utc).timestamp()
    entry = {
        "trace_id": str(trace_id)[:128],
        "question": (question or "")[:2000],
        "answer": (answer or "")[:6000],
        "session_id": (session_id or "")[:64],
        "user_id": (user_id or "")[:64],
        "langfuse_trace_id": (langfuse_trace_id or "")[:128],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "_ts": now_ts,
    }

    async with _trace_lock:
        _trace_context[entry["trace_id"]] = entry
        await _prune_trace_context(now_ts)

    try:
        r = await _get_redis()
        if r:
            import json
            await r.set(f"trace_ctx:{entry['trace_id']}", json.dumps(entry), ex=TRACE_CONTEXT_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"[TRACE] Redis persist failed: {e}")


async def get_trace_context(trace_id: str) -> dict:
    if not trace_id:
        return {}
    key = str(trace_id)[:128]
    async with _trace_lock:
        payload = _trace_context.get(key)

    if not payload:
        # Not in this worker's local cache - check Redis before giving up.
        # This is what actually closes Bug #4: without this, any worker
        # that didn't register the trace itself treats it as unknown, and
        # the ownership check in routes.py fails open on unknown traces.
        try:
            r = await _get_redis()
            if r:
                raw = await r.get(f"trace_ctx:{key}")
                if raw:
                    import json
                    payload = json.loads(raw)
                    async with _trace_lock:
                        _trace_context[key] = payload
        except Exception as e:
            logger.warning(f"[TRACE] Redis fetch failed: {e}")

    if not payload:
        return {}
    return {
        "trace_id": payload.get("trace_id", ""),
        "question": payload.get("question", ""),
        "answer": payload.get("answer", ""),
        "session_id": payload.get("session_id", ""),
        "user_id": payload.get("user_id", ""),
        "langfuse_trace_id": payload.get("langfuse_trace_id", ""),
        "created_at": payload.get("created_at", ""),
    }


async def record_feedback_event(
    *,
    value: int,
    rating: int,
    user_id: str,
    source: str,
    trace_id: str = "",
    session_id: str = "",
    question: str = "",
    answer: str = "",
    comment: str = "",
    judge_score: Optional[float] = None,
) -> None:
    event = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": source[:32],
        "trace_id": (trace_id or "")[:128],
        "session_id": (session_id or "")[:64],
        "user_id": (user_id or "")[:64],
        "value": int(value),
        "rating": int(rating),
        "judge_score": float(judge_score) if judge_score is not None else None,
        "question": (question or "")[:400],
        "answer": (answer or "")[:800],
        "comment": (comment or "")[:300],
    }

    async with _feedback_lock:
        _feedback_events.append(event)


async def get_recent_feedback_events(limit: int = 50) -> list:
    safe_limit = max(1, min(int(limit or 50), FEEDBACK_EVENTS_BUFFER_SIZE))
    async with _feedback_lock:
        events = list(_feedback_events)
    if safe_limit < len(events):
        events = events[-safe_limit:]
    events.reverse()
    return events

async def _check_injection_spike(client) -> None:
    try:
        since = (datetime.now(timezone.utc) - timedelta(minutes=SPIKE_WINDOW_MIN)).isoformat()
        r = await (client.table("events").select("id", count="exact")
             .in_("type", INJECTION_TYPES)
             .gte("created_at", since).execute())
        if (r.count or 0) >= SPIKE_THRESHOLD:
            logger.warning(f"[MONITORING] Injection spike: >{SPIKE_THRESHOLD} in {SPIKE_WINDOW_MIN} minutes.")
            try:
                import sentry_sdk
                sentry_sdk.capture_message(f"Injection spike: >{SPIKE_THRESHOLD} in {SPIKE_WINDOW_MIN} minutes", level="warning")
            except ImportError:
                pass
    except Exception:
        pass

async def _get_conv_id(client, session_id: str) -> Optional[int]:
    if not _is_valid_uuid(session_id):
        return None
    r = await client.table("conversations").select("id").eq("session_id", session_id).limit(1).execute()
    return r.data[0]["id"] if r.data else None

def _is_valid_uuid(value: str) -> bool:
    if not value:
        return False
    try:
        uuid.UUID(str(value))
        return True
    except Exception:
        return False

def _normalize_user_id(user_id: str) -> str:
    """Extracts the pure UUID from a guest_id (e.g., 'guest_abc-...' → 'abc-...').
    Supabase requires a valid UUID in the user_id column."""
    if not user_id:
        return user_id
    if user_id.startswith("guest_"):
        candidate = user_id[len("guest_"):]
        if _is_valid_uuid(candidate):
            return candidate
    return user_id

async def _get_or_create_conversation(client, session_id: str, user_id: str) -> Optional[int]:
    # WHY (Bug #8): this used to be check-then-insert (_get_conv_id, then
    # insert if not found) with no DB constraint behind it. Two concurrent
    # /api/ask calls on the same session_id could both see "not found" and
    # both insert, creating duplicate conversation rows with history split
    # across them. get_or_create_conversation() (Postgres function, see
    # docs/supabase_schema.sql) does this atomically via
    # INSERT ... ON CONFLICT (session_id) at the DB level - Postgres
    # serializes the conflict resolution, so no race window remains.
    #
    # This requires the conversations_session_id_key UNIQUE constraint to
    # exist. On an existing deployment, run
    # docs/migration_conversations_dedup.sql first (it de-duplicates any
    # rows this race may have already produced before adding the
    # constraint) - a bare ALTER TABLE would fail on existing duplicates.
    try:
        if not _is_valid_uuid(session_id):
            return None
        normalized_uid = _normalize_user_id(user_id)
        if not _is_valid_uuid(normalized_uid):
            # Guest ID (or other) that never normalized to a UUID. auth.py
            # now rejects these at the door (Bug #7), so this should be
            # unreachable for new sessions - kept as a safety net for
            # already-established sessions predating that fix.
            logger.warning(f"[MEMORY] _get_or_create_conversation: non-UUID user_id after normalization: {user_id!r}")
            return None
        result = await client.rpc(
            "get_or_create_conversation",
            {"p_session_id": session_id, "p_user_id": normalized_uid},
        ).execute()
        return result.data if isinstance(result.data, int) else None
    except Exception as e:
        logger.warning(f"[MEMORY] _get_or_create_conversation: {e}")
        return None

def _messages_to_history(messages: list) -> list:
    # Order stabilization to mitigate Supabase non-determinism on identical timestamps.
    normalized = sorted(
        messages,
        key=lambda m: (str(m.get("created_at", "")), int(m.get("id", 0) or 0), 0 if m.get("role") == "user" else 1)
    ) if any(m.get("created_at") or m.get("id") for m in messages) else messages

    pairs, pending_question = [], ""
    for msg in normalized:
        content = msg.get("content", "")
        if msg.get("role") == "user":
            pending_question = content
        elif msg.get("role") == "assistant" and pending_question:
            pairs.append({"question": pending_question, "answer": content})
            pending_question = ""
    return pairs

async def get_history(session_id: str) -> list:
    client = await _get_client()
    if not client or not session_id:
        return []
    try:
        cid = await _get_conv_id(client, session_id)
        if not cid:
            return []
        r = await (client.table("messages").select("id, role, content, created_at")
             .eq("conversation_id", cid)
             .order("created_at", desc=True)
             .limit(HISTORY_LIMIT).execute())
        return _messages_to_history(list(reversed(r.data or [])))
    except Exception as e:
        logger.warning(f"[MEMORY] get_history: {e}")
        return []

async def get_conversation(session_id: str) -> list:
    client = await _get_client()
    if not client or not session_id:
        return []
    try:
        cid = await _get_conv_id(client, session_id)
        if not cid:
            return []
        r = await (client.table("messages").select("id, role, content, created_at")
             .eq("conversation_id", cid)
             .order("created_at").execute())
        return _messages_to_history(r.data or [])
    except Exception as e:
        logger.warning(f"[MEMORY] get_conversation: {e}")
        return []

async def conversation_belongs_to_user(session_id: str, user_id: str, joined_after: str = "") -> bool:
    """Check that a conversation belongs to the user, optionally scoped by tenant join date.

    WHY: T8 leak fix. Without the joined_after filter, a user invited to
    tenant Y could reopen conversations they had in tenant X (before they
    joined Y). The joined_after timestamp comes from user_roles.created_at.
    """
    client = await _get_client()
    if not client or not session_id or not user_id:
        return False
    try:
        normalized_uid = _normalize_user_id(user_id)
        q = (client.table("conversations").select("id, created_at")
             .eq("session_id", session_id).eq("user_id", normalized_uid)
             .limit(1))
        if joined_after:
            q = q.gte("created_at", joined_after)
        r = await q.execute()
        return bool(r.data)
    except Exception as e:
        logger.warning(f"[MEMORY] conversation_belongs_to_user: {e}")
        return False

async def get_conversation_owner(session_id: str) -> str:
    client = await _get_client()
    if not client or not session_id:
        return ""
    try:
        r = await (client.table("conversations").select("user_id")
             .eq("session_id", session_id).limit(1).execute())
        # Returns the pure UUID stored in DB
        return r.data[0].get("user_id", "") if r.data else ""
    except Exception as e:
        logger.warning(f"[MEMORY] get_conversation_owner: {e}")
        return ""

async def delete_conversation(session_id: str) -> None:
    client = await _get_client()
    if not client or not session_id:
        return
    try:
        cid = await _get_conv_id(client, session_id)
        if not cid:
            return
        await client.table("messages").delete().eq("conversation_id", cid).execute()
        await client.table("conversations").delete().eq("id", cid).execute()
    except Exception as e:
        logger.warning(f"[MEMORY] delete_conversation: {e}")

async def save_exchange(session_id: str, question: str, answer: str, user_id: str = "",
                        sources: list = None, context_chunks: list = None) -> None:
    client = await _get_client()
    if not client or not session_id:
        return
    try:
        normalized_uid = _normalize_user_id(user_id)
        cid = await _get_or_create_conversation(client, session_id, normalized_uid)
        if cid:
            assistant_row = {"conversation_id": cid, "role": "assistant", "content": answer, "user_id": normalized_uid}
            if sources or context_chunks:
                assistant_row["payload"] = {
                    **({"sources": sources} if sources else {}),
                    **({"context_chunks": context_chunks} if context_chunks else {}),
                }
            await client.table("messages").insert([
                {"conversation_id": cid, "role": "user", "content": question, "user_id": normalized_uid},
                assistant_row,
            ]).execute()
    except Exception as e:
        logger.warning(f"[MEMORY] save_exchange: {e}")

async def get_user_summary(user_id: str, tenant_id: str = "") -> str:
    """Retrieve the long-term summary for a user, scoped by tenant.

    WHY: without tenant_id, a user invited to multiple tenants would retrieve
    the summary accumulated under another tenant, leaking that tenant's facts
    into the LLM prompt (T7 leak).

    Implementation: the summary is stored under a composite key
    "{tenant_id}:{user_id}" in the user_id column. When tenant_id is empty
    (single-tenant / legacy mode), the key is just user_id (backward compat).
    No DB migration required: the column already exists and accepts text.
    """
    client = await _get_client()
    if not client or not user_id:
        return ""
    try:
        normalized_uid = _normalize_user_id(user_id)
        composite_key = f"{tenant_id}:{normalized_uid}" if tenant_id else normalized_uid
        r = await client.table("user_memory").select("summary").eq("user_id", composite_key).limit(1).execute()
        return r.data[0]["summary"] if r.data else ""
    except Exception as e:
        logger.warning(f"[MEMORY] get_user_summary: {e}")
        return ""

async def save_user_summary(user_id: str, summary: str, tenant_id: str = "") -> None:
    """Persist the long-term summary for a user, scoped by tenant.

    See get_user_summary for the composite-key approach (no DB migration).
    """
    client = await _get_client()
    if not client or not user_id:
        return
    try:
        normalized_uid = _normalize_user_id(user_id)
        composite_key = f"{tenant_id}:{normalized_uid}" if tenant_id else normalized_uid
        await client.table("user_memory").upsert({"user_id": composite_key, "summary": summary}).execute()
        logger.info(f"[MEMORY] Summary updated for user '{normalized_uid[:8]}...' (tenant={tenant_id or 'default'})")
    except Exception as e:
        logger.warning(f"[MEMORY] save_user_summary: {e}")

async def get_user_conversations(user_id: str, joined_after: str = "") -> list:
    """Returns [{id, title, created_at}] for a user, newest first.
    Uses a single join query: conversations -> first user message per conversation.

    WHY: T8 leak fix. When joined_after is set (ISO timestamp from user_roles.created_at),
    only conversations created after the user joined the current tenant are returned.
    Prevents a user invited to tenant Y from seeing conversations they had in
    tenant X before joining Y.
    """
    client = await _get_client()
    if not client or not user_id:
        return []
    try:
        normalized_uid = _normalize_user_id(user_id)
        # One query: conversations with their first user message via FK join
        q = (client.table("conversations")
             .select("id, session_id, created_at, messages(content, role, created_at)")
             .eq("user_id", normalized_uid)
             .eq("messages.role", "user"))
        if joined_after:
            q = q.gte("created_at", joined_after)
        r = await q.order("created_at", desc=True).limit(50).execute()
        result = []
        for row in (r.data or []):
            msgs = row.get("messages") or []
            # Sort by created_at to get the first user message
            msgs_sorted = sorted(msgs, key=lambda m: m.get("created_at", ""))
            if msgs_sorted:
                c = msgs_sorted[0]["content"]
                title = c[:45] + ("…" if len(c) > 45 else "")
            else:
                title = "Conversation"
            result.append({"id": row["session_id"], "title": title, "created_at": row["created_at"]})
        return result
    except Exception as e:
        logger.warning(f"[MEMORY] get_user_conversations: {e}")
        return []

async def count_user_exchanges(user_id: str) -> int:
    client = await _get_client()
    if not client or not user_id:
        return 0
    try:
        normalized_uid = _normalize_user_id(user_id)
        r = await (client.table("messages").select("id", count="exact")
             .eq("user_id", normalized_uid).eq("role", "user").execute())
        return r.count or 0
    except Exception as e:
        logger.warning(f"[MEMORY] count_user_exchanges: {e}")
        return 0

async def get_stats() -> dict:
    client = await _get_client()
    if not client:
        return {"error": "Supabase not configured", "counts": {}, "events": []}
    try:
        event_types = [
            "question", "injection_regex", "injection_lakera", "rate_limit", "error",
            "voice", "tts", "upload", "upload_blocked", "reindex", "fallback",
            "feedback_vote", "feedback_legacy",
        ]
        counts = {}
        for t in event_types:
            r = await client.table("events").select("id", count="exact").eq("type", t).execute()
            counts[t] = r.count or 0

        latency_r = await (client.table("events").select("latency_ms").eq("type", "question")
                     .not_.is_("latency_ms", "null").order("created_at", desc=True).limit(STATS_LATENCY_LIMIT).execute())
        latencies = [row["latency_ms"] for row in latency_r.data if row.get("latency_ms")]
        avg_latency = int(sum(latencies) / len(latencies)) if latencies else 0

        recent = await client.table("events").select("*").order("created_at", desc=True).limit(STATS_EVENTS_LIMIT).execute()
        since = (datetime.now(timezone.utc) - timedelta(minutes=SPIKE_WINDOW_MIN)).isoformat()
        r_spike = await client.table("events").select("id", count="exact").in_("type", INJECTION_TYPES).gte("created_at", since).execute()
        spike_count = r_spike.count or 0

        injections_blocked = counts.get("injection_regex", 0) + counts.get("injection_lakera", 0)
        total_questions    = counts.get("question", 0)
        errors             = counts.get("error", 0)
        total_events       = total_questions + errors or 1
        error_rate_pct     = round(errors / total_events * 100, 1)

        # Median latencies
        sorted_lat = sorted(latencies)
        mid = len(sorted_lat) // 2
        latency_p50 = sorted_lat[mid] if sorted_lat else 0

        return {
            # Expected keys by frontend
            "total_questions":    total_questions,
            "latency_p50":        latency_p50,
            "injections_blocked": injections_blocked,
            "error_rate_pct":     error_rate_pct,
            "last_events":        recent.data,
            "injection_spike":    spike_count >= SPIKE_THRESHOLD,
            # Retained raw data
            "counts":             counts,
            "avg_latency_ms":     avg_latency,
        }
    except Exception as e:
        logger.error(f"[MONITORING] get_stats: {e}")
        return {"error": str(e), "counts": {}, "events": []}
