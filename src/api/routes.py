import asyncio
import concurrent.futures
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Optional

_LOG_REDACT = re.compile(
    r'(Bearer\s+)[A-Za-z0-9\-._~+/]+=*'
    r'|((?:api.?key|token|password|secret)\s*[:=]\s*)\S+',
    re.IGNORECASE,
)

def _sanitize_log(entry: dict) -> dict:
    msg = _LOG_REDACT.sub(lambda m: (m.group(1) or m.group(2)) + '[REDACTED]', entry.get("msg", ""))
    return {**entry, "msg": msg[:1000]}

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from src.api.auth import get_current_user, get_tenant_id, get_tenant_join_date, require_monitoring
from src.api.limiter import limiter, scaled_limit, IS_DEGRADED
from src.api.blueprints.admin import admin_router
from src.api.blueprints.media import media_router
from src.api.blueprints.monitoring_bp import monitoring_router
from src.api.blueprints.user_mgmt import user_mgmt_router, ADMIN_EMAILS, _get_supabase_admin
from src.generation.generator import generate_user_summary, reformulate_question, stream_response, send_langfuse_score
from src.ingestion.run import index_data
from src.memory.vector_memory import add_user_memory, search_user_memories
from src.monitoring.tracker import (
    conversation_belongs_to_user, count_user_exchanges, delete_conversation, get_conversation,
    get_conversation_owner, get_history, get_trace_context, get_user_conversations,
    get_user_summary, record_feedback_event, register_trace_context, save_exchange,
    save_user_summary, track,
)
from src.search.search import search_passages
from src.security.validator import valider_entree

# ── Semantic cache ────────────────────────────────────────────────────────
from src.caching.semantic_cache import check as cache_check
from src.caching.semantic_cache import store as cache_store, stats as cache_stats

logger = logging.getLogger(__name__)

SUMMARY_UPDATE_INTERVAL = int(os.getenv("SUMMARY_UPDATE_INTERVAL", "5"))
IMPORTANCE_THRESHOLD    = int(os.getenv("SUMMARY_IMPORTANCE_MIN_LEN", "80"))
MAX_LOCK_CACHE_SIZE     = max(100, int(os.getenv("MAX_USER_LOCKS", "5000")))
BACKGROUND_WORKERS      = max(2, int(os.getenv("BACKGROUND_MAX_WORKERS", "8")))
MAX_RESPONSE_SECONDS    = float(os.getenv("MAX_RESPONSE_SECONDS", "0"))

_user_locks:  defaultdict = defaultdict(threading.Lock)
_locks_mutex              = threading.Lock()
_executor                 = concurrent.futures.ThreadPoolExecutor(max_workers=BACKGROUND_WORKERS)


def _try_acquire_user_lock(uid: str) -> Optional[threading.Lock]:
    """Get uid's lock and non-blocking-acquire it, atomically with respect
    to pruning. Returns the acquired lock (caller must .release() it when
    done), or None if it was already held by someone else.

    WHY (Bug): the old _get_user_lock() returned a lock reference, and the
    caller acquired it as a SEPARATE step right after. Pruning runs under
    _locks_mutex too, but only during the get step - in the narrow window
    between "get the lock object" and "acquire it", the pruner could
    decide that same lock is currently unheld and evict it from the dict.
    A second caller arriving after the eviction would then get a BRAND
    NEW lock object for the same uid (defaultdict auto-creates one) -
    two different Lock objects both nominally guarding uid's critical
    section, breaking mutual exclusion. Doing get+acquire as one
    operation under the same mutex as pruning closes that window: by the
    time this function returns an acquired lock, pruning cannot have
    touched it in between.
    """
    with _locks_mutex:
        if len(_user_locks) >= MAX_LOCK_CACHE_SIZE and uid not in _user_locks:
            removed = 0
            for key, lock in list(_user_locks.items()):
                if removed >= 50:
                    break
                if lock.acquire(blocking=False):
                    lock.release()
                    del _user_locks[key]
                    removed += 1
        lock = _user_locks[uid]
        return lock if lock.acquire(blocking=False) else None


async def _run_background_summary(uid: str, history: list, tenant_id: str = "") -> None:
    # WHY: Non-blocking lock ensures only one summary task runs per user.
    # tenant_id is passed through to get_user_summary/save_user_summary so the
    # summary is scoped to the tenant (T7 leak fix, no DB migration).
    lock = _try_acquire_user_lock(uid)
    if lock is None:
        return
    try:
        old_summary = await get_user_summary(uid, tenant_id=tenant_id)
        new_summary = await generate_user_summary(history, old_summary)
        if new_summary:
            try:
                from src.security.pii_masker import mask
                new_summary = mask(new_summary)
            except Exception:
                pass
            await save_user_summary(uid, new_summary, tenant_id=tenant_id)
    except Exception as e:
        logger.warning(f"Background summary failed: {e}")
    finally:
        lock.release()


def _is_uuid(value: str) -> bool:
    if not value:
        return False
    try:
        uuid.UUID(str(value))
        return True
    except Exception:
        return False


async def _resolve_feedback_context(session_id: str = "", question: str = "", answer: str = "") -> tuple[str, str]:
    q = (question or "").strip()
    a = (answer or "").strip()
    if (q and a) or not session_id:
        return q, a

    history = await get_history(session_id)
    if not history:
        return q, a

    last = history[-1]
    return q or (last.get("question") or ""), a or (last.get("answer") or "")


def _build_context_chunks(passages: list[str], sources: list[str]) -> list[dict]:
    """Build the exact passages sent to the LLM along with their associated source."""
    chunks = []
    if not passages:
        return chunks
    for i, passage in enumerate(passages):
        src = sources[i] if i < len(sources) else "unknown source"
        chunks.append({"source": src.split("/")[-1], "passage": passage})
    return chunks


class AskBody(BaseModel):
    question: str
    session_id: str = ""

class ReindexBody(BaseModel):
    force: bool = False

class FeedbackBody(BaseModel):
    session_id: str
    rating: int          # 1-5
    comment: str = ""


class FeedbackVoteBody(BaseModel):
    trace_id: str
    value: int           # -1 or +1
    session_id: str = ""
    question: str = ""
    answer: str = ""
    comment: str = ""


router = APIRouter()


@router.get("/health")
async def health_check():
    from src.ingestion.run import BM25_CORPUS_FILE
    from src.ingestion.vector_store import _get_client as get_qdrant
    from src.monitoring.tracker import _get_client as get_supabase

    checks = {
        "llm_key":      bool(os.getenv("LLM_API_KEY") or os.getenv("OPENROUTER_API_KEY") or os.getenv("OPENAI_API_KEY")),
        "bm25_corpus":  os.path.exists(BM25_CORPUS_FILE),
        "vector_memory": os.getenv("VECTOR_MEMORY_ENABLED", "false").lower() != "false",
        # WHY (Bug, follow-up to Bug #5): IS_DEGRADED means Redis was
        # configured but unreachable after retries, so this worker's rate
        # limiter fell back to memory:// - scaled_limit() compensates the
        # configured limits, but this should still be visible/alertable
        # rather than silent, since it signals Redis itself needs
        # attention regardless of the compensation.
        "rate_limiter_degraded": IS_DEGRADED,
    }
    try:
        get_qdrant().get_collections()
        checks["qdrant"] = True
    except Exception:
        checks["qdrant"] = False
    try:
        supabase = await get_supabase()
        if supabase:
            await supabase.table("events").select("id").limit(1).execute()
            checks["supabase"] = True
        else:
            checks["supabase"] = False
    except Exception:
        checks["supabase"] = False
    try:
        import redis as redis_lib
        r = redis_lib.from_url(os.getenv("REDIS_URL", "redis://localhost:6379"), socket_connect_timeout=1)
        r.ping()
        checks["redis"] = True
    except Exception:
        checks["redis"] = False

    is_healthy = (
        all(v for k, v in checks.items() if k not in ("vector_memory", "redis", "rate_limiter_degraded"))
        and not checks["rate_limiter_degraded"]
    )
    return JSONResponse(
        {"status": "ok" if is_healthy else "degraded", "checks": checks},
        status_code=200 if is_healthy else 207,
    )


@router.get("/api/auth/config")
@limiter.limit(scaled_limit("20/minute"))
async def get_auth_config(request: Request):
    return {
        "supabase_url":      os.getenv("SUPABASE_URL", ""),
        "supabase_anon_key": os.getenv("SUPABASE_ANON_KEY", ""),
    }


@router.get("/api/auth/me")
async def get_user_identity(user_id: str = Depends(get_current_user)):
    email = ""
    try:
        supa = _get_supabase_admin()
        res = supa.auth.admin.get_user_by_id(user_id)
        email = res.user.email.lower() if res.user else ""
    except Exception:
        pass
    return {"user_id": user_id, "email": email, "is_admin": email in ADMIN_EMAILS}


@router.post("/api/ask")
@limiter.limit(scaled_limit("2/5seconds;30/minute;500/day"))
async def ask_oracle(request: Request, body: AskBody, user_id: str = Depends(get_current_user)):
    trace_id = str(uuid.uuid4())
    req_id  = trace_id[:8]
    start   = time.time()
    question = body.question.strip()

    if not question:
        return JSONResponse({"error": "Question vide"}, status_code=400)

    if not user_id:
        return JSONResponse({"error": "Authentication required."}, status_code=401)

    if body.session_id:
        owner = await get_conversation_owner(body.session_id)
        from src.monitoring.tracker import _normalize_user_id as _norm_uid
        if owner and owner != _norm_uid(user_id):
            return JSONResponse({"error": "Access denied"}, status_code=403)

    # WHY: Resolve the tenant_id once for the whole request — it scopes
    # vector search, BM25, and semantic cache to the caller's tenant.
    # An invited member (user_roles.tenant_id != user_id) gets the inviter's tenant.
    tenant_id = await get_tenant_id(user_id)

    # PII masking before security validation
    try:
        from src.security.pii_masker import mask
        question = mask(question)
    except Exception as e:
        logger.debug(f"PII masker skipped: {e}")

    validation = await valider_entree(question)
    if not validation["valid"]:
        bt = validation.get("type", "")
        reason = (validation.get("reason", "") or "").lower()
        # Lakera often returns type=prompt_injection; we distinguish via the reason.
        is_lakera = (
            bt in ("jailbreak", "lakera", "lakera_prompt_attack")
            or "lakera" in reason
            or "prompt_attack" in reason
        )
        await track("injection_lakera" if is_lakera else "injection_regex", detail=question[:200])
        msg = ("Prompt injection attempt detected and blocked."
               if bt in ("prompt_injection", "jailbreak") else
               "This question is outside the scope of the indexed documents.")
        return StreamingResponse(
            iter([f"data: {json.dumps({'type': 'meta', 'sources': [], 'passages': [], 'context_chunks': [], 'confidence': 0})}\n\n",
                  f"data: {json.dumps({'type': 'text', 'text': msg})}\n\n",
                  f"data: {json.dumps({'type': 'done', 'trace_id': trace_id, 'question_for_feedback': question})}\n\n"]),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── Semantic cache check ──────────────────────────────────────────────
    cached_result = await cache_check(question, tenant_id=tenant_id)
    if cached_result is not None:
        cached_data, _ = cached_result if isinstance(cached_result, tuple) else (cached_result, None)
        cached_text = cached_data.get("answer", "")
        cached_sources = cached_data.get("sources", [])
        cached_chunks = cached_data.get("context_chunks", [])
        
        await register_trace_context(trace_id, question, cached_text, body.session_id, user_id)
        logger.info(f"[{req_id}] Cached response returned")
        if body.session_id:
            # Fire and forget in the background (or await if we want to be sure)
            asyncio.create_task(save_exchange(body.session_id, question, cached_text, user_id))
        return StreamingResponse(
            iter([f"data: {json.dumps({'type': 'meta', 'sources': cached_sources, 'passages': [], 'context_chunks': cached_chunks, 'confidence': 100})}\n\n",
                  f"data: {json.dumps({'type': 'text', 'text': cached_text})}\n\n",
                  f"data: {json.dumps({'type': 'done', 'model': 'cache', 'trace_id': trace_id, 'question_for_feedback': question})}\n\n"]),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # The 3 calls are independent; run them in parallel.
    # search_user_memories is synchronous (vector_memory.py) → wrap in asyncio.to_thread.
    # WHY: previously, search_user_memories was called twice — once synchronously
    # (blocking the event loop) on the line above, and once via asyncio.to_thread.
    # The synchronous call's result was never used; only the to_thread result was kept.
    # This both wasted a Qdrant query and blocked the event loop for ~20-50ms.
    history, summary, memories = await asyncio.gather(
        get_history(body.session_id),
        get_user_summary(user_id, tenant_id=tenant_id),
        asyncio.to_thread(search_user_memories, user_id, question, 3, tenant_id),
        return_exceptions=True
    )
    
    if isinstance(history, Exception):
        logger.warning(f"[{req_id}] history fetch failed: {history}")
        history = []
    if isinstance(summary, Exception):
        logger.warning(f"[{req_id}] summary fetch failed: {summary}")
        summary = ""
    if isinstance(memories, Exception):
        logger.warning(f"[{req_id}] memory fetch failed: {memories}")
        memories = []

    t_ref = time.time()
    query = await reformulate_question(question, history)
    logger.info(f"[{req_id}] reformulation={int((time.time()-t_ref)*1000)}ms")

    t_search = time.time()
    passages, raw_sources, conf_scores, tie_subjects = await search_passages(query, tenant_id=tenant_id)
    logger.info(f"[{req_id}] search={int((time.time()-t_search)*1000)}ms passages={len(passages)}")

    if not passages:
        no_data_msg = "Les archives ne contiennent aucune information sur ce sujet."
        await register_trace_context(trace_id, question, no_data_msg, body.session_id, user_id)
        if body.session_id:
            await save_exchange(body.session_id, question, no_data_msg, user_id)
        return StreamingResponse(
            iter([f"data: {json.dumps({'type': 'meta', 'sources': [], 'passages': [], 'context_chunks': [], 'confidence': 0})}\n\n",
                  f"data: {json.dumps({'type': 'text', 'text': no_data_msg})}\n\n",
                  f"data: {json.dumps({'type': 'done', 'trace_id': trace_id, 'question_for_feedback': question})}\n\n"]),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Score de confiance moyen (0–100 %)
    confidence_pct = round(sum(conf_scores) / len(conf_scores) * 100) if conf_scores else 0
    unique_sources = list(dict.fromkeys(s.split("/")[-1] for s in raw_sources))

    async def event_stream():
        accumulated, model_used = [], []
        langfuse_trace_id = None
        timed_out = False
        context_chunks = _build_context_chunks(passages, raw_sources)
        try:
            yield f"data: {json.dumps({'type': 'meta', 'sources': unique_sources, 'passages': passages, 'context_chunks': context_chunks, 'confidence': confidence_pct})}\n\n"

            langfuse_ids = []
            try:
                # stream_response is now async (async generator)
                async for chunk in stream_response(question, passages, unique_sources, history,
                                            model_used=model_used, user_summary=summary,
                                            vector_memories=memories,
                                            langfuse_trace_ids=langfuse_ids,
                                            tie_subjects=tie_subjects):
                    
                    if MAX_RESPONSE_SECONDS > 0 and (time.time() - start) > MAX_RESPONSE_SECONDS:
                        timed_out = True
                        logger.warning(f"[{req_id}] response timeout after {MAX_RESPONSE_SECONDS}s")
                        break
                    
                    accumulated.append(chunk)
                    yield f"data: {json.dumps({'type': 'text', 'text': chunk})}\n\n"
                    
                if langfuse_ids:
                    langfuse_trace_id = langfuse_ids[0]

            except Exception as e:
                await track("error", detail=str(e)[:200])
                yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
                return

            model_name = model_used[0] if model_used else "unknown"
            if timed_out:
                yield f"data: {json.dumps({'type': 'text', 'text': ' [Reponse interrompue pour respecter la latence cible.]'})}\n\n"
                model_name = f"{model_name} [timeout]"

            answer = "".join(accumulated)
            await register_trace_context(trace_id, question, answer, body.session_id, user_id,
                                   langfuse_trace_id=langfuse_trace_id)
            yield f"data: {json.dumps({'type': 'done', 'model': model_name, 'trace_id': trace_id, 'question_for_feedback': question})}\n\n"

            if body.session_id:
                await save_exchange(body.session_id, question, answer, user_id,
                                    sources=unique_sources, context_chunks=context_chunks)
                await cache_store(question, answer, tenant_id=tenant_id, source_files=unique_sources, context_chunks=context_chunks)
                
                if len(question) + len(answer) > IMPORTANCE_THRESHOLD:
                    async def _summary_logic():
                        count = await count_user_exchanges(user_id)
                        if count > 0 and count % SUMMARY_UPDATE_INTERVAL == 0:
                            await _run_background_summary(user_id, history, tenant_id=tenant_id)
                    
                    asyncio.create_task(_summary_logic())
                    asyncio.create_task(asyncio.to_thread(add_user_memory, user_id, question, answer, tenant_id))

            latency = int((time.time() - start) * 1000)
            await track("question", detail=f"{question[:150]} | model:{model_name}", latency_ms=latency)
            # ── B2B Usage tracking ──
            try:
                from src.api.blueprints.admin import _increment_usage
                await _increment_usage(user_id, tokens_in=len(question) // 4, tokens_out=len(answer) // 4)
            except Exception:
                pass
            logger.info(f"[{req_id}] {model_name} ({latency}ms)")

        except Exception as e:
            await track("error", detail=str(e)[:200])
            logger.error(f"[{req_id}] Stream error: {e}")
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/feedback")
async def submit_feedback(body: FeedbackBody, user_id: str = Depends(get_current_user)):
    """Human-in-the-Loop cycle: store the feedback, trigger the judge if rating <= 2."""
    if not (1 <= body.rating <= 5):
        return JSONResponse({"error": "rating must be between 1 and 5"}, status_code=400)

    async def _persist_and_judge():
        from src.monitoring.tracker import _get_client
        question, answer = await _resolve_feedback_context(body.session_id)

        client = await _get_client()
        if client and _is_uuid(body.session_id):
            try:
                # supabase-py v2 supporte await sur .execute()
                await client.table("feedback").insert({
                    "session_id": body.session_id,
                    "user_id":    user_id,
                    "rating":     body.rating,
                    "comment":    body.comment[:500] if body.comment else "",
                }).execute()
            except Exception as e:
                logger.warning(f"[FEEDBACK] Storage failed: {e}")

        value = 1 if body.rating >= 4 else (-1 if body.rating <= 2 else 0)
        await record_feedback_event(
            value=value,
            rating=body.rating,
            user_id=user_id,
            source="legacy",
            session_id=body.session_id,
            question=question,
            answer=answer,
            comment=body.comment,
        )
        await track("feedback_legacy", detail=f"rating:{body.rating} session:{body.session_id[:8]}")

    asyncio.create_task(_persist_and_judge())
    return {"ok": True}


@router.post("/api/feedback/vote")
async def submit_feedback_vote(body: FeedbackVoteBody, user_id: str = Depends(get_current_user)):
    trace_id = (body.trace_id or "").strip()
    if not trace_id:
        return JSONResponse({"error": "trace_id requis"}, status_code=400)
    if body.value not in (-1, 1):
        return JSONResponse({"error": "value doit etre -1 ou 1"}, status_code=400)

    context = await get_trace_context(trace_id)
    trace_owner = (context.get("user_id") or "").strip()
    from src.monitoring.tracker import _normalize_user_id as _norm_uid
    if trace_owner and trace_owner != _norm_uid(user_id):
        return JSONResponse({"error": "Acces refuse"}, status_code=403)

    session_id = (body.session_id or context.get("session_id") or "").strip()
    if session_id:
        owner = await get_conversation_owner(session_id)
        if owner and owner != _norm_uid(user_id):
            return JSONResponse({"error": "Acces refuse"}, status_code=403)

    question, answer = await _resolve_feedback_context(
        session_id,
        question=body.question or context.get("question", ""),
        answer=body.answer or context.get("answer", ""),
    )
    rating = 5 if body.value > 0 else 1

    async def _persist_vote():
        from src.monitoring.tracker import _get_client

        client = await _get_client()
        safe_comment = body.comment[:500] if body.comment else ""
        db_comment = (f"[trace:{trace_id[:16]}] {safe_comment}").strip()
        if client and _is_uuid(session_id):
            try:
                await client.table("feedback").insert({
                    "session_id": session_id,
                    "user_id":    user_id,
                    "rating":     rating,
                    "comment":    db_comment,
                }).execute()
            except Exception as e:
                logger.warning(f"[FEEDBACK] Vote storage failed: {e}")

        await record_feedback_event(
            value=body.value,
            rating=rating,
            user_id=user_id,
            source="vote",
            trace_id=trace_id,
            session_id=session_id,
            question=question,
            answer=answer,
            comment=body.comment,
        )
        await track("feedback_vote", detail=f"value:{body.value} trace:{trace_id[:8]} session:{session_id[:8]}")
        await send_langfuse_score(trace_id, body.value, body.comment)

    asyncio.create_task(_persist_vote())
    return {"ok": True}


@router.post("/api/reindex")
@limiter.limit(scaled_limit("5/hour"))
async def trigger_reindex(request: Request, body: ReindexBody):
    require_monitoring(request)
    try:
        # index_data is heavy and synchronous; run it in a thread.
        # Admin endpoint: no tenant_id (global reindex of all tenant subdirs).
        # Per-tenant reindex should go through /api/upload (which scopes by user's tenant_id).
        result = await asyncio.to_thread(index_data, force_reindex=body.force, tenant_id="")
        await track("reindex", detail=f"force={body.force} | {'changed' if result else 'none'}")
        return {"message": "Indexing complete." if result else "Already up to date."}
    except Exception as e:
        logger.error(f"Reindex error: {e}")
        return JSONResponse({"error": "Internal error"}, status_code=500)


@router.get("/api/conversations")
async def get_history_by_session(session_id: str = "", user_id: str = Depends(get_current_user)):
    if not session_id:
        return JSONResponse({"error": "session_id required"}, status_code=400)
    # WHY: scope conversation access by tenant join date (T8 leak fix).
    tenant_id = await get_tenant_id(user_id)
    joined_after = await get_tenant_join_date(user_id, tenant_id) if tenant_id else ""
    if not await conversation_belongs_to_user(session_id, user_id, joined_after=joined_after or ""):
        return JSONResponse({"error": "Access denied"}, status_code=403)
    return {"exchanges": await get_conversation(session_id)}


@router.get("/api/conversations/list")
async def list_user_conversations(user_id: str = Depends(get_current_user)):
    if not user_id:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    # WHY: scope conversation list by tenant join date (T8 leak fix).
    # A user invited to tenant Y at time T should not see conversations they
    # had in tenant X before T.
    tenant_id = await get_tenant_id(user_id)
    joined_after = await get_tenant_join_date(user_id, tenant_id) if tenant_id else ""
    return {"conversations": await get_user_conversations(user_id, joined_after=joined_after or "")}


@router.get("/api/conversations/messages")
async def get_messages_for_session(session_id: str = "", user_id: str = Depends(get_current_user)):
    if not session_id:
        return JSONResponse({"error": "session_id required"}, status_code=400)
    tenant_id = await get_tenant_id(user_id)
    joined_after = await get_tenant_join_date(user_id, tenant_id) if tenant_id else ""
    if not await conversation_belongs_to_user(session_id, user_id, joined_after=joined_after or ""):
        return JSONResponse({"error": "Access denied"}, status_code=403)
    client = None
    try:
        from src.monitoring.tracker import _get_client, _get_conv_id
        client = await _get_client()
        if not client:
            return {"messages": []}
        cid = await _get_conv_id(client, session_id)
        if not cid:
            return {"messages": []}
        r = await (client.table("messages").select("id, role, content, payload, created_at")
             .eq("conversation_id", cid)
             .order("id").execute())
        return {"messages": r.data or []}
    except Exception as e:
        logger.warning(f"get_messages_for_session: {e}")
        return {"messages": []}


@router.delete("/api/conversations")
async def delete_history_by_session(session_id: str = "", user_id: str = Depends(get_current_user)):
    if not session_id:
        return JSONResponse({"error": "session_id required"}, status_code=400)
    tenant_id = await get_tenant_id(user_id)
    joined_after = await get_tenant_join_date(user_id, tenant_id) if tenant_id else ""
    if not await conversation_belongs_to_user(session_id, user_id, joined_after=joined_after or ""):
        return JSONResponse({"error": "Access denied"}, status_code=403)
    await delete_conversation(session_id)
    return {"ok": True}


@router.get("/api/monitoring/logs")
async def get_system_logs(request: Request):
    require_monitoring(request)
    logs = getattr(request.app.state, "log_buffer", None)
    return {"logs": [_sanitize_log(e) for e in (logs or [])]}



@router.get("/api/cache/stats")
async def get_cache_stats(request: Request):
    """Return semantic cache metadata — accessible via monitoring key."""
    require_monitoring(request)
    return await cache_stats()



def register_routes(app: FastAPI, log_buffer: deque = None) -> None:
    # WHY: Attaching the buffer to app state avoids circular imports in monitoring.
    if log_buffer is not None:
        app.state.log_buffer = log_buffer
    app.include_router(router)
    app.include_router(admin_router)
    app.include_router(media_router)
    app.include_router(monitoring_router)
    app.include_router(user_mgmt_router)
