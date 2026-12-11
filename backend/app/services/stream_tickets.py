"""Single-use stream tickets held in process memory.

The backend runs as one uvicorn process (see backend.Dockerfile), so a
lock-guarded dict is enough to make tickets single-use. Running several
workers or replicas would need a shared store (for example a Postgres table)
because a ticket issued by one process could not be consumed by another.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from app.schemas.streaming import StreamScope, StreamTicketClaims


STREAM_TICKET_KEY_PREFIX = "stream_ticket:"
MAX_STREAM_TICKET_TTL_SECONDS = 60
INVALID_STREAM_TICKET_DETAIL = "Invalid or expired stream ticket"


class StreamTicketError(ValueError):
    """Raised when a single-use stream ticket cannot be consumed."""


@dataclass(frozen=True)
class _StoredTicket:
    payload: str
    expires_at: float


class StreamTicketService:
    def __init__(
        self,
        *,
        max_ttl_seconds: int = MAX_STREAM_TICKET_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        requested_max_ttl = int(max_ttl_seconds)
        if requested_max_ttl <= 0:
            raise ValueError("max_ttl_seconds must be positive")
        self.max_ttl_seconds = min(requested_max_ttl, MAX_STREAM_TICKET_TTL_SECONDS)
        self._clock = clock or time.time
        self._tickets: dict[str, _StoredTicket] = {}
        # A plain lock: the critical sections never await, so this is safe from
        # any event loop and keeps issue/consume atomic.
        self._lock = threading.Lock()

    async def issue(self, claims: StreamTicketClaims, ttl_seconds: int = MAX_STREAM_TICKET_TTL_SECONDS) -> str:
        ttl = min(int(ttl_seconds), self.max_ttl_seconds)
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive")

        raw_ticket = secrets.token_urlsafe(32)
        now = self._clock()
        issued_at = int(now)
        payload = {
            "scope": claims.scope.value,
            "principal_user_id": str(claims.principal_user_id),
            "patient_id": str(claims.patient_id),
            "care_episode_id": str(claims.care_episode_id) if claims.care_episode_id else None,
            "issued_at": issued_at,
            "expires_at": issued_at + ttl,
        }
        key = self._key(raw_ticket)
        with self._lock:
            self._purge_expired(now)
            if key in self._tickets:
                raise RuntimeError("Could not issue stream ticket")
            self._tickets[key] = _StoredTicket(
                payload=json.dumps(payload, separators=(",", ":")),
                expires_at=now + ttl,
            )
        return raw_ticket

    async def consume(self, raw_ticket: str, expected_scope: StreamScope) -> StreamTicketClaims:
        if not isinstance(raw_ticket, str) or not raw_ticket:
            raise StreamTicketError(INVALID_STREAM_TICKET_DETAIL)

        key = self._key(raw_ticket)
        now = self._clock()
        with self._lock:
            stored = self._tickets.pop(key, None)
            self._purge_expired(now)

        if stored is None or stored.expires_at <= now:
            raise StreamTicketError(INVALID_STREAM_TICKET_DETAIL)

        try:
            data = json.loads(stored.payload)
            scope = StreamScope(data["scope"])
            principal_user_id = UUID(str(data["principal_user_id"]))
            patient_id = UUID(str(data["patient_id"]))
            care_episode_raw = data["care_episode_id"]
            care_episode_id = UUID(str(care_episode_raw)) if care_episode_raw else None
            issued_at = int(data["issued_at"])
            expires_at = int(data["expires_at"])
            if expires_at <= issued_at or expires_at <= int(now):
                raise ValueError("expired")
            if scope != StreamScope(expected_scope):
                raise ValueError("wrong scope")
            if scope is StreamScope.PATIENT_REHAB:
                if care_episode_id is not None:
                    raise ValueError("malformed patient ticket")
                if principal_user_id != patient_id:
                    raise ValueError("contradictory patient ticket")
            if scope is StreamScope.DOCTOR_EPISODE_MONITOR and care_episode_id is None:
                raise ValueError("malformed doctor ticket")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise StreamTicketError(INVALID_STREAM_TICKET_DETAIL) from exc

        return StreamTicketClaims(
            scope=scope,
            principal_user_id=principal_user_id,
            patient_id=patient_id,
            care_episode_id=care_episode_id,
        )

    def _purge_expired(self, now: float) -> None:
        expired = [key for key, ticket in self._tickets.items() if ticket.expires_at <= now]
        for key in expired:
            del self._tickets[key]

    @staticmethod
    def _key(raw_ticket: str) -> str:
        digest = hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()
        return f"{STREAM_TICKET_KEY_PREFIX}{digest}"
