"""Contract checks for in-process stream tickets and the live monitor broker.

Runs without any external service. Run with
``cd backend && python scripts/test_stream_tickets_contract.py``.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.schemas.streaming import StreamScope, StreamTicketClaims
from app.services.live_monitor_broker import LiveMonitorBroker, patient_stream_channel
from app.services.stream_tickets import (
	INVALID_STREAM_TICKET_DETAIL,
	MAX_STREAM_TICKET_TTL_SECONDS,
	STREAM_TICKET_KEY_PREFIX,
	StreamTicketError,
	StreamTicketService,
)


class _Clock:
	def __init__(self, now: float = 1_000_000.0) -> None:
		self.now = now

	def __call__(self) -> float:
		return self.now


def _patient_claims() -> StreamTicketClaims:
	patient_id = uuid4()
	return StreamTicketClaims(
		scope=StreamScope.PATIENT_REHAB,
		principal_user_id=patient_id,
		patient_id=patient_id,
		care_episode_id=None,
	)


def _doctor_claims() -> StreamTicketClaims:
	return StreamTicketClaims(
		scope=StreamScope.DOCTOR_EPISODE_MONITOR,
		principal_user_id=uuid4(),
		patient_id=uuid4(),
		care_episode_id=uuid4(),
	)


async def _expect_rejected(service: StreamTicketService, ticket: str, scope: StreamScope) -> None:
	try:
		await service.consume(ticket, scope)
	except StreamTicketError as exc:
		assert str(exc) == INVALID_STREAM_TICKET_DETAIL
	else:
		raise AssertionError("expected the stream ticket to be rejected")


async def test_ticket_is_single_use() -> None:
	service = StreamTicketService()
	claims = _doctor_claims()
	ticket = await service.issue(claims)
	consumed = await service.consume(ticket, StreamScope.DOCTOR_EPISODE_MONITOR)
	assert consumed == claims
	await _expect_rejected(service, ticket, StreamScope.DOCTOR_EPISODE_MONITOR)


async def test_ticket_is_stored_by_hash_only() -> None:
	service = StreamTicketService()
	ticket = await service.issue(_patient_claims())
	keys = list(service._tickets)
	assert keys == [StreamTicketService._key(ticket)]
	assert keys[0].startswith(STREAM_TICKET_KEY_PREFIX)
	assert ticket not in keys[0]


async def test_expired_ticket_is_rejected() -> None:
	clock = _Clock()
	service = StreamTicketService(clock=clock)
	ticket = await service.issue(_patient_claims(), ttl_seconds=10)
	clock.now += 10
	await _expect_rejected(service, ticket, StreamScope.PATIENT_REHAB)


async def test_expired_tickets_are_purged() -> None:
	clock = _Clock()
	service = StreamTicketService(clock=clock)
	await service.issue(_patient_claims(), ttl_seconds=5)
	clock.now += 6
	await service.issue(_patient_claims(), ttl_seconds=5)
	assert len(service._tickets) == 1


async def test_ttl_is_capped() -> None:
	clock = _Clock()
	service = StreamTicketService(max_ttl_seconds=600, clock=clock)
	assert service.max_ttl_seconds == MAX_STREAM_TICKET_TTL_SECONDS
	ticket = await service.issue(_patient_claims(), ttl_seconds=600)
	clock.now += MAX_STREAM_TICKET_TTL_SECONDS
	await _expect_rejected(service, ticket, StreamScope.PATIENT_REHAB)


async def test_scope_mismatch_is_rejected_and_burns_ticket() -> None:
	service = StreamTicketService()
	claims = _patient_claims()
	ticket = await service.issue(claims)
	await _expect_rejected(service, ticket, StreamScope.DOCTOR_EPISODE_MONITOR)
	await _expect_rejected(service, ticket, StreamScope.PATIENT_REHAB)


async def test_unknown_and_empty_tickets_are_rejected() -> None:
	service = StreamTicketService()
	await _expect_rejected(service, "", StreamScope.PATIENT_REHAB)
	await _expect_rejected(service, "not-a-ticket", StreamScope.PATIENT_REHAB)


async def test_concurrent_consume_succeeds_once() -> None:
	service = StreamTicketService()
	ticket = await service.issue(_doctor_claims())
	results = await asyncio.gather(
		*(service.consume(ticket, StreamScope.DOCTOR_EPISODE_MONITOR) for _ in range(5)),
		return_exceptions=True,
	)
	assert sum(not isinstance(item, Exception) for item in results) == 1
	assert all(isinstance(item, StreamTicketError) for item in results if isinstance(item, Exception))


async def test_broker_delivers_to_subscriber() -> None:
	broker = LiveMonitorBroker()
	channel = patient_stream_channel("patient-1")
	async with broker.subscribe(channel) as frames:
		assert broker.publish(channel, "frame-1") == 1
		assert await asyncio.wait_for(frames.get(), timeout=1) == "frame-1"
	assert broker.subscriber_count(channel) == 0


async def test_broker_drops_frames_without_subscribers() -> None:
	broker = LiveMonitorBroker()
	assert broker.publish(patient_stream_channel("nobody"), "frame") == 0
	async with broker.subscribe(patient_stream_channel("other")) as frames:
		assert broker.publish(patient_stream_channel("nobody"), "frame") == 0
		assert frames.empty()


async def test_broker_drops_oldest_frame_when_full() -> None:
	broker = LiveMonitorBroker(queue_size=2)
	channel = patient_stream_channel("patient-2")
	async with broker.subscribe(channel) as frames:
		for frame in ("a", "b", "c"):
			broker.publish(channel, frame)
		assert [frames.get_nowait(), frames.get_nowait()] == ["b", "c"]


async def test_broker_fans_out_to_every_subscriber() -> None:
	broker = LiveMonitorBroker()
	channel = patient_stream_channel("patient-3")
	async with broker.subscribe(channel) as first, broker.subscribe(channel) as second:
		assert broker.publish(channel, "frame") == 2
		assert first.get_nowait() == "frame"
		assert second.get_nowait() == "frame"
		assert broker.subscriber_count(channel) == 2


TESTS = [
	test_ticket_is_single_use,
	test_ticket_is_stored_by_hash_only,
	test_expired_ticket_is_rejected,
	test_expired_tickets_are_purged,
	test_ttl_is_capped,
	test_scope_mismatch_is_rejected_and_burns_ticket,
	test_unknown_and_empty_tickets_are_rejected,
	test_concurrent_consume_succeeds_once,
	test_broker_delivers_to_subscriber,
	test_broker_drops_frames_without_subscribers,
	test_broker_drops_oldest_frame_when_full,
	test_broker_fans_out_to_every_subscriber,
]


def main() -> None:
	for test in TESTS:
		asyncio.run(test())
	print("stream tickets contract ok")


if __name__ == "__main__":
	main()
