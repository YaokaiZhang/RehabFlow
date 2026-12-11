from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from collections.abc import Mapping
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.streaming import get_stream_ticket_service
from app.core.config import get_settings
from app.core.security import Principal, get_current_principal
from app.db.models import AIChatTurnReceipt, AIMessage, AISession, CareEpisode, Patient, ai_message_ordering
from app.db.session import get_db
from app.schemas.ai_chat import AIChatSessionRequest, AIChatTurnRequest
from app.schemas.streaming import StreamScope
from app.services.ai_chat_access import (
    PATIENT_SESSION_INVALID_DETAIL,
    AuthorizedAIChat,
    authorize_ai_chat,
)
from app.services.ai_chat_presentation import presentation_from_result, safe_exercise_cards, safe_next_step
from app.services.ai_turn_persistence import safe_chat_sources
from app.services.dtw_service import score_motion
from app.services.live_monitor_broker import live_monitor_broker, patient_stream_channel
from app.services.stream_tickets import StreamTicketError

router = APIRouter(tags=["streaming"])
settings = get_settings()
logger = logging.getLogger(__name__)
DEBUG_GRAPH = bool(settings.debug)

_PRIVACY_SAFE_SOURCE_IDS = frozenset({"response", "rehab_knowledge:public"})
_PRIVACY_SOURCE_PREFIXES = frozenset(
    {
        "conversation",
        "episode",
        "care_episode",
        "memory_item",
        "memory_document",
        "patient_memory",
        "ai_message",
        "triage_summary",
        "rehab_activity",
        "retrieved_doc",
        "knowledge_document",
        "rehab_knowledge",
    }
)


def _privacy_safe_source_id(value: object) -> str:
    source_id = str(value or "").strip()
    if not source_id:
        return ""
    if source_id in _PRIVACY_SAFE_SOURCE_IDS:
        return source_id
    prefix, separator, physical_id = source_id.partition(":")
    if separator and prefix in _PRIVACY_SOURCE_PREFIXES and physical_id:
        handle = hashlib.sha256(physical_id.encode("utf-8")).hexdigest()[:24]
        return f"{prefix}:{handle}"
    return f"source:{hashlib.sha256(source_id.encode('utf-8')).hexdigest()[:24]}"


def _safe_evaluation_telemetry(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    safe = {
        key: value[key]
        for key in (
            "model_call_attempts",
            "tool_call_attempts",
            "total_tokens",
            "repair_attempts",
            "elapsed_ms",
            "budget",
            "evidence_fanout",
            "execution_failures",
            "reviewer_outcomes",
        )
        if key in value
    }
    for key in ("selected_source_ids", "evidence_source_ids"):
        if key in value:
            raw_ids = value[key]
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            safe[key] = [
                _privacy_safe_source_id(item)
                for item in raw_ids
                if isinstance(item, (str, int))
            ] if isinstance(raw_ids, (list, tuple, set, frozenset)) else []
    raw_catalog_ids = value.get("catalog_ids")
    if isinstance(raw_catalog_ids, (list, tuple)):
        # Public exercise-catalog ids, not patient data.
        safe["catalog_ids"] = [str(item) for item in raw_catalog_ids if isinstance(item, (str, int))]
    raw_calls = value.get("tool_calls", value.get("tool_events", []))
    if isinstance(raw_calls, (list, tuple)):
        safe["tool_calls"] = [
            {
                key: item[key]
                for key in (
                    "call_id",
                    "tool_name",
                    "attempt",
                    "outcome",
                    "latency_ms",
                    "result_count",
                    "failure_category",
                    "retry_count",
                )
                if key in item
            }
            for item in raw_calls
            if isinstance(item, Mapping)
        ]
    return _json_safe_response(safe)

AI_CHAT_STREAM_ERROR_DETAIL = "AI chat temporarily unavailable."
PATIENT_STREAM_LOOP_ERROR_DETAIL = "Movement stream temporarily unavailable."
DOCTOR_STREAM_LOOP_ERROR_DETAIL = "Movement monitor temporarily unavailable."
# How long the doctor monitor waits for a frame before re-checking the socket.
_DOCTOR_MONITOR_IDLE_SECONDS = 1.0


def _json_safe_response(value):
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _json_safe_response(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe_response(item) for item in value]

    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        try:
            return _json_safe_response(tolist())
        except (TypeError, ValueError):
            pass

    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _json_safe_response(item())
        except (TypeError, ValueError):
            pass

    return str(value)


def _safe_debug_trace(value: object) -> list[dict[str, object]]:
    if not isinstance(value, (list, tuple)):
        return []
    allowed_keys = {"step", "timestamp", "node", "attempt", "route", "routing_decision", "failure_category", "model_call", "status", "elapsed_ms", "input_tokens", "output_tokens", "total_tokens", "model_call_attempts", "tool_call_attempts", "repair_attempts", "grounding_passed", "safety_passed"}
    safe_events = []
    for raw_event in value:
        if not isinstance(raw_event, Mapping):
            continue
        event = {}
        for raw_key, raw_value in raw_event.items():
            key = str(raw_key)
            if key not in allowed_keys:
                continue
            if isinstance(raw_value, (bool, int)):
                event[key] = raw_value
            elif isinstance(raw_value, str) and len(raw_value) <= 128 and all(char.isalnum() or char in ".:_/-+" for char in raw_value):
                event[key] = raw_value
        packet_tokens = raw_event.get("context_packet_tokens")
        if isinstance(packet_tokens, Mapping):
            event["context_packet_tokens"] = {str(node): tokens for node, tokens in packet_tokens.items() if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0}
        safe_events.append(event)
    return safe_events


def _build_ai_chat_response(current_session_id: str | None, result: dict, include_debug: bool) -> dict:
    response = {
        "event": "response",
        "session_id": current_session_id,
        "status": result.get("status", "completed"),
        "response": result.get("final_response", "No response generated"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "sources": safe_chat_sources(result.get("web_sources", result.get("sources", []))),
    }
    response["routing_decision"] = result.get("routing_decision")
    response["needs_more_info"] = result.get("needs_more_info")
    response["safety_passed"] = result.get("safety_passed")
    presentation = presentation_from_result(result)
    response["next_step"] = presentation["next_step"]
    response["exercise_cards"] = presentation["exercise_cards"]
    originating_event_id = result.get("evidence_turn_id") or result.get("trace_turn_id")
    if originating_event_id:
        response["originating_event_id"] = str(originating_event_id)

    if include_debug:
        response["debug_trace"] = _safe_debug_trace(result.get("debug_trace", []))
        response["tool_calling_used"] = result.get("tool_calling_used")
        response["tool_calling_error"] = result.get("tool_calling_error", "")
        retrieved_docs = result.get("retrieved_docs", [])
        response["retrieved_doc_count"] = (
            len(retrieved_docs) if isinstance(retrieved_docs, (list, tuple)) else 0
        )
        response["evaluation_telemetry"] = _safe_evaluation_telemetry(
            result.get("evaluation_telemetry", {})
        )

    return _json_safe_response(response)


def run_rehab_graph(
    user_input: str,
    session_id: str | None = None,
    patient_id: str | None = None,
    care_episode_id: str | None = None,
    *,
    principal_id: str | None = None,
) -> dict:
    # Keep this lightweight proxy patchable in websocket tests while deferring
    # LangGraph/Qwen imports until the AI chat endpoint actually needs them.
    from app.ai.graph_execution import run_rehab_graph as _run_rehab_graph

    return _run_rehab_graph(
        user_input,
        session_id,
        patient_id,
        care_episode_id=care_episode_id,
        principal_id=principal_id,
    )


async def ai_chat_stream(websocket: WebSocket, session_id: str) -> None:
    """Compatibility helper for the maintained offline AI chat socket contract."""
    await websocket.accept()
    current_session_id = None if session_id == "new" else session_id
    try:
        while True:
            incoming = await websocket.receive_json()
            user_input = str(incoming.get("message") or "").strip()
            include_debug = DEBUG_GRAPH
            if not user_input:
                continue
            patient_id = incoming.get("patient_id") if current_session_id is None else None
            result = await asyncio.to_thread(
                run_rehab_graph,
                user_input,
                current_session_id,
                patient_id,
            )
            current_session_id = result.get("session_id", current_session_id)
            await websocket.send_json(
                _build_ai_chat_response(
                    current_session_id,
                    result,
                    include_debug,
                )
            )
    except WebSocketDisconnect:
        return
    except Exception as exc:
        logger.error("[ws:ai_chat:error] failure_category=runtime_error")
        await websocket.send_json({"event": "error", "detail": AI_CHAT_STREAM_ERROR_DETAIL})


async def _reject_stream(websocket: WebSocket) -> None:
    await websocket.close(code=1008)


@router.websocket("/rehab/stream")
async def patient_rehab_stream(websocket: WebSocket) -> None:
    ticket = websocket.query_params.get("ticket", "")
    try:
        claims = await get_stream_ticket_service().consume(ticket, StreamScope.PATIENT_REHAB)
    except StreamTicketError:
        await _reject_stream(websocket)
        return

    if claims.scope is not StreamScope.PATIENT_REHAB:
        await _reject_stream(websocket)
        return

    patient_id = str(claims.patient_id)
    await websocket.accept()

    channel = patient_stream_channel(patient_id)
    try:
        while True:
            try:
                incoming = await websocket.receive_json()
                coordinates = incoming.get("coordinates", [])
                current_score = score_motion(coordinates)

                payload = {
                    "patient_id": patient_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "coordinates": coordinates,
                    "current_score": current_score,
                }

                live_monitor_broker.publish(channel, json.dumps(payload))
                await websocket.send_json({"event": "score", **payload})

            except WebSocketDisconnect:
                break
            except Exception:
                logger.warning("[ws:patient_stream] failure_category=stream_loop_failed")
                await websocket.send_json(
                    {"event": "error", "detail": PATIENT_STREAM_LOOP_ERROR_DETAIL}
                )

    except Exception:
        logger.warning("[ws:patient_stream] failure_category=stream_failed")
        await websocket.send_json({"event": "error", "detail": "Service temporarily unavailable."})
        await websocket.close(code=1011)


@router.websocket("/doctor/monitor/episodes/{care_episode_id}")
async def doctor_monitor_stream(websocket: WebSocket, care_episode_id: str) -> None:
    ticket = websocket.query_params.get("ticket", "")
    try:
        claims = await get_stream_ticket_service().consume(ticket, StreamScope.DOCTOR_EPISODE_MONITOR)
        path_episode_id = UUID(care_episode_id)
    except (StreamTicketError, ValueError):
        await _reject_stream(websocket)
        return

    if claims.scope is not StreamScope.DOCTOR_EPISODE_MONITOR:
        await _reject_stream(websocket)
        return

    if claims.care_episode_id != path_episode_id:
        await _reject_stream(websocket)
        return

    patient_id = str(claims.patient_id)
    await websocket.accept()

    channel = patient_stream_channel(patient_id)
    try:
        async with live_monitor_broker.subscribe(channel) as frames:
            await websocket.send_json({"event": "subscribed", "care_episode_id": str(path_episode_id)})
            disconnect = asyncio.ensure_future(websocket.receive())
            try:
                while True:
                    frame_wait = asyncio.ensure_future(frames.get())
                    done, _ = await asyncio.wait(
                        {disconnect, frame_wait},
                        timeout=_DOCTOR_MONITOR_IDLE_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if frame_wait not in done:
                        frame_wait.cancel()
                    if disconnect in done:
                        message = disconnect.result()
                        if message.get("type") == "websocket.disconnect":
                            break
                        # Doctors only listen; ignore anything they send.
                        disconnect = asyncio.ensure_future(websocket.receive())
                    if frame_wait in done:
                        try:
                            await websocket.send_text(frame_wait.result())
                        except WebSocketDisconnect:
                            break
                        except Exception:
                            logger.warning("[ws:doctor_monitor] failure_category=monitor_loop_failed")
                            await websocket.send_json(
                                {"event": "error", "detail": DOCTOR_STREAM_LOOP_ERROR_DETAIL}
                            )
            finally:
                disconnect.cancel()

    except WebSocketDisconnect:
        return
    except Exception:
        logger.warning("[ws:doctor_monitor] failure_category=monitor_failed")
        try:
            await websocket.send_json({"event": "error", "detail": "Service temporarily unavailable."})
        except Exception:
            pass


_AI_CHAT_NOT_FOUND_DETAIL = "AI chat resource not found"
_AI_CHAT_RUNTIME_UNAVAILABLE_DETAIL = "AI chat runtime is unavailable"

class _LegacyAIChatTurnService:
    """Compatibility adapter for callers without the lifespan checkpointer.

    It maps an initial clarification interrupt to the HTTP response contract,
    but cannot durably resume it. The application lifespan path remains the
    supported path for checkpoint-backed clarification resume.
    """

    def invoke_turn(
        self,
        user_input: str,
        access: AuthorizedAIChat,
        *,
        idempotency_key: str | None = None,
        workflow_version: str | None = None,
    ) -> dict:
        result = run_rehab_graph(
            user_input,
            access.session_id,
            str(access.patient_id),
            care_episode_id=(
                str(access.care_episode_id) if access.care_episode_id is not None else None
            ),
            principal_id=str(access.patient_id),
        )
        if not isinstance(result, dict):
            return result
        for pending in result.get("__interrupt__") or ():
            value = getattr(pending, "value", pending)
            if not isinstance(value, Mapping) or value.get("kind") != "clarification":
                continue
            mapped = dict(result)
            mapped.pop("__interrupt__", None)
            mapped["status"] = "clarification_required"
            mapped["clarification_question"] = str(value.get("question") or "")
            mapped["final_response"] = mapped["clarification_question"]
            mapped.setdefault("session_id", access.session_id)
            return mapped
        return result



def _authorize_ai_chat_patient(db: Session, principal: Principal) -> Patient:
	if principal.role != "patient":
		raise HTTPException(status_code=403, detail="Only patients can use AI chat")

	patient = db.query(Patient).filter(Patient.patient_id == principal.user_id).first()
	if patient is None:
		raise HTTPException(status_code=401, detail=PATIENT_SESSION_INVALID_DETAIL)
	return patient


def _receipt_sources_for_assistant_messages(
    db: Session,
    session_id: UUID,
    assistant_messages: list[AIMessage],
) -> dict[UUID, list[dict[str, str]]]:
    if not assistant_messages:
        return {}
    receipts = (
        db.query(AIChatTurnReceipt)
        .filter(AIChatTurnReceipt.session_id == session_id)
        .filter(AIChatTurnReceipt.status.in_(("completed", "interrupted")))
        .order_by(AIChatTurnReceipt.created_at.asc(), AIChatTurnReceipt.id.asc())
        .all()
    )
    replayable_sources: list[list[dict[str, str]]] = []
    for receipt in receipts:
        payload = receipt.response_payload if isinstance(receipt.response_payload, Mapping) else {}
        if not payload or not payload.get("final_response"):
            continue
        replayable_sources.append(safe_chat_sources(payload.get("web_sources", payload.get("sources", []))))
    return {
        message.message_id: sources
        for message, sources in zip(assistant_messages, replayable_sources)
    }


def _chat_message_dict(message: AIMessage, fallback_sources: object = None) -> dict[str, object]:
    metadata = message.message_metadata if isinstance(message.message_metadata, Mapping) else {}
    sources = safe_chat_sources(metadata.get("sources")) if message.sender_role == "assistant" else []
    if not sources and message.sender_role == "assistant":
        sources = safe_chat_sources(fallback_sources)
    payload = {
        "message_id": message.message_id,
        "sender_role": message.sender_role,
        "content": message.content,
        "created_at": message.created_at,
    }
    if sources:
        payload["sources"] = sources
    if message.sender_role == "assistant":
        next_step = safe_next_step(metadata.get("next_step"))
        payload["next_step"] = next_step
        payload["exercise_cards"] = (
            safe_exercise_cards(metadata.get("exercise_cards")) if next_step == "ready" else []
        )
    return payload


def _chat_session_row(session: AISession, messages: list[AIMessage]) -> dict[str, object]:
	user_message = next((message for message in messages if message.sender_role == "user"), None)
	last_message_at = max(
		(message.created_at for message in messages if message.created_at is not None),
		default=None,
	)
	return {
		"session_id": session.session_id,
		"title": session.title,
		"care_episode_id": session.care_episode_id,
		"created_at": session.created_at,
		"updated_at": session.updated_at,
		"last_message_at": last_message_at or session.updated_at or session.created_at,
		"message_count": len(messages),
		"preview": (user_message.content or "").strip()[:160] if user_message else "",
	}


@router.get("/ai/chat/sessions")
def list_ai_chat_sessions(
	principal: Principal = Depends(get_current_principal),
	db: Session = Depends(get_db),
) -> dict[str, list[dict[str, object]]]:
	patient = _authorize_ai_chat_patient(db, principal)
	sessions = db.query(AISession).filter(AISession.patient_id == patient.patient_id).all()
	if not sessions:
		return {"sessions": []}

	session_ids = [session.session_id for session in sessions]
	messages = (
		db.query(AIMessage)
		.filter(AIMessage.session_id.in_(session_ids))
		.order_by(*ai_message_ordering())
		.all()
	)
	messages_by_session: dict[UUID, list[AIMessage]] = {session_id: [] for session_id in session_ids}
	for message in messages:
		messages_by_session.setdefault(message.session_id, []).append(message)

	rows = [_chat_session_row(session, messages_by_session.get(session.session_id, [])) for session in sessions]
	rows.sort(
		key=lambda row: row["last_message_at"].timestamp() if row["last_message_at"] is not None else 0,
		reverse=True,
	)
	return {"sessions": jsonable_encoder(rows)}


@router.get("/ai/chat/{session_id}")
def get_ai_chat_session(
	session_id: str,
	principal: Principal = Depends(get_current_principal),
	db: Session = Depends(get_db),
) -> dict[str, object]:
	access = authorize_ai_chat(db, principal, session_id=session_id, care_episode_id=None)
	session = (
		db.query(AISession)
		.filter(AISession.session_id == UUID(access.session_id), AISession.patient_id == access.patient_id)
		.first()
	)
	if session is None:
		raise HTTPException(status_code=404, detail=_AI_CHAT_NOT_FOUND_DETAIL)
	messages = db.query(AIMessage).filter(AIMessage.session_id == session.session_id).order_by(*ai_message_ordering()).all()
	assistant_messages = [message for message in messages if message.sender_role == "assistant"]
	receipt_sources = _receipt_sources_for_assistant_messages(db, session.session_id, assistant_messages)
	row = _chat_session_row(session, messages)
	row["messages"] = [_chat_message_dict(message, receipt_sources.get(message.message_id)) for message in messages]
	return jsonable_encoder(row)


@router.delete("/ai/chat/{session_id}", status_code=204)
def delete_ai_chat_session(
	session_id: str,
	http_request: Request = None,
	principal: Principal = Depends(get_current_principal),
	db: Session = Depends(get_db),
) -> Response:
	access = authorize_ai_chat(db, principal, session_id=session_id, care_episode_id=None)
	session = (
		db.query(AISession)
		.filter(AISession.session_id == UUID(access.session_id), AISession.patient_id == access.patient_id)
		.first()
	)
	if session is None:
		raise HTTPException(status_code=404, detail=_AI_CHAT_NOT_FOUND_DETAIL)

	runtime = getattr(getattr(http_request, "app", None), "state", None)
	runtime = getattr(runtime, "agent_runtime", None)
	delete_thread = getattr(runtime, "delete_thread", None)
	if callable(delete_thread):
		try:
			delete_thread(access.session_id)
		except Exception as exc:
			logger.exception("[ai_chat:delete] checkpoint deletion failed")
			raise HTTPException(status_code=503, detail="AI chat could not be deleted.") from exc

	db.delete(session)
	try:
		db.commit()
	except Exception as exc:
		db.rollback()
		logger.warning("[db:error] failure_category=chat_session_deletion_failed")
		raise HTTPException(status_code=500, detail="AI chat could not be deleted.") from exc
	return Response(status_code=204)


def _authorize_new_ai_chat(
	db: Session,
	principal: Principal,
	*,
	care_episode_id,
) -> AuthorizedAIChat:
	patient = _authorize_ai_chat_patient(db, principal)

	episode = None
	if care_episode_id is not None:
		episode = (
			db.query(CareEpisode)
			.filter(
				CareEpisode.care_episode_id == care_episode_id,
				CareEpisode.patient_id == patient.patient_id,
			)
			.first()
		)
		if episode is None:
			raise HTTPException(status_code=404, detail=_AI_CHAT_NOT_FOUND_DETAIL)

	session = AISession(
		patient_id=patient.patient_id,
		care_episode_id=episode.care_episode_id if episode is not None else None,
	)
	db.add(session)
	try:
		db.commit()
	except Exception as exc:
		db.rollback()
		logger.warning("[db:error] failure_category=chat_session_persistence_failed")
		raise HTTPException(status_code=500, detail="Failed to start rehab chat session") from exc

	return AuthorizedAIChat(
		patient_id=patient.patient_id,
		session_id=str(session.session_id),
		care_episode_id=episode.care_episode_id if episode is not None else None,
	)


@router.post("/ai/chat/session")
def ai_chat_new(
    request: AIChatSessionRequest,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict:
    access = _authorize_new_ai_chat(
        db,
        principal,
        care_episode_id=request.care_episode_id,
    )
    return {
        "event": "session_created",
        "session_id": access.session_id,
        "care_episode_id": access.care_episode_id,
    }


def _authorize_ai_chat_turn(
    session_id: str,
    request: AIChatTurnRequest,
    principal: Principal,
    db: Session,
) -> tuple[str, AuthorizedAIChat]:
    user_input = request.message.strip()
    if not user_input:
        raise HTTPException(status_code=400, detail="Message is required.")
    if session_id == "new":
        access = _authorize_new_ai_chat(db, principal, care_episode_id=request.care_episode_id)
    else:
        access = authorize_ai_chat(
            db,
            principal,
            session_id=session_id,
            care_episode_id=request.care_episode_id,
        )
    return user_input, access


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


_AI_CHAT_STREAM_HEARTBEAT_SECONDS = 15.0


@router.post("/ai/chat/{session_id}/stream")
async def ai_chat_turn_stream(
    session_id: str,
    request: AIChatTurnRequest,
    http_request: Request = None,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Run one chat turn and stream its progress as Server-Sent Events.

    Emits ``session`` first, then ``progress`` events (fixed stage labels only) while the
    turn runs, then exactly one ``response`` event carrying the same payload as
    ``POST /ai/chat/{session_id}``, or one ``error`` event. The reply is sent only after
    safety and grounding review, so the patient never sees an unreviewed draft.
    """
    user_input, access = _authorize_ai_chat_turn(session_id, request, principal, db)
    app_state = getattr(getattr(http_request, "app", None), "state", None)
    turn_service = getattr(app_state, "ai_chat_turn_service", None)
    if turn_service is None:
        raise HTTPException(status_code=503, detail=_AI_CHAT_RUNTIME_UNAVAILABLE_DETAIL)
    # Deferred like run_rehab_graph: app.ai imports the full graph stack.
    from app.ai.turn_progress import progress_sink

    current_session_id = access.session_id
    include_debug = DEBUG_GRAPH
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    def sink(stage: str, label: str) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, (stage, label))

    def run_turn() -> dict:
        with progress_sink(sink):
            return turn_service.invoke_turn(
                user_input,
                access,
                idempotency_key=request.idempotency_key,
                workflow_version=request.workflow_version,
            )

    async def events():
        yield _sse("session", {"session_id": current_session_id})
        turn = asyncio.ensure_future(asyncio.to_thread(run_turn))
        last_stage = None
        while True:
            getter = asyncio.ensure_future(queue.get())
            done, _ = await asyncio.wait(
                {turn, getter},
                timeout=_AI_CHAT_STREAM_HEARTBEAT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if getter in done:
                stage, label = getter.result()
                if stage != last_stage:
                    last_stage = stage
                    yield _sse("progress", {"stage": stage, "label": label})
                continue
            getter.cancel()
            if turn in done:
                break
            yield ": keep-alive\n\n"
        try:
            result = turn.result()
        except HTTPException as exc:
            yield _sse("error", {"status": exc.status_code, "detail": str(exc.detail)})
            return
        except Exception:
            logger.error("[http:ai_chat_stream:error] failure_category=runtime_error")
            yield _sse("error", {"status": 500, "detail": "AI chat request failed."})
            return
        yield _sse("response", _build_ai_chat_response(current_session_id, result, include_debug))

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/ai/chat/{session_id}")
async def ai_chat_turn(
    session_id: str,
    request: AIChatTurnRequest,
    http_request: Request = None,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict:
    user_input, access = _authorize_ai_chat_turn(session_id, request, principal, db)

    current_session_id = access.session_id
    include_debug = DEBUG_GRAPH

    if include_debug:
        logger.info(
            "[http:ai_chat] session_id=%s message_length=%s",
            current_session_id,
            len(user_input),
        )

    try:
        app_state = getattr(getattr(http_request, "app", None), "state", None)
        turn_service = getattr(app_state, "ai_chat_turn_service", None)
        if turn_service is None:
            raise HTTPException(status_code=503, detail=_AI_CHAT_RUNTIME_UNAVAILABLE_DETAIL)
        result = await asyncio.to_thread(
            turn_service.invoke_turn,
            user_input,
            access,
            idempotency_key=request.idempotency_key,
            workflow_version=request.workflow_version,
        )

        if include_debug:
            logger.info("[http:ai_chat] graph_result_keys=%s", list(result.keys()))
            logger.info("[http:ai_chat] debug_trace=%s", result.get("debug_trace", []))

        return _build_ai_chat_response(current_session_id, result, include_debug)
    except HTTPException:
        raise
    except Exception:
        logger.error("[http:ai_chat:error] failure_category=runtime_error")
        raise HTTPException(status_code=500, detail="AI chat request failed.") from None
