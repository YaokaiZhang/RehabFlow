"""In-process relay from a patient's pose stream to doctor live monitors.

The backend runs as one uvicorn process (see backend.Dockerfile), so patient
and doctor websockets share this broker's memory. Running several workers or
replicas would need a shared channel such as Postgres LISTEN/NOTIFY.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

DEFAULT_SUBSCRIBER_QUEUE_SIZE = 32


class LiveMonitorBroker:
    def __init__(self, *, queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE) -> None:
        if queue_size <= 0:
            raise ValueError("queue_size must be positive")
        self._queue_size = queue_size
        self._channels: dict[str, set[asyncio.Queue[str]]] = {}

    def publish(self, channel: str, message: str) -> int:
        """Deliver ``message`` to every subscriber without blocking.

        A slow subscriber whose queue is full loses its oldest frame. Returns the
        number of subscribers the message was queued for.
        """
        subscribers = self._channels.get(channel)
        if not subscribers:
            return 0
        for queue in tuple(subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(message)
        return len(subscribers)

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[asyncio.Queue[str]]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self._queue_size)
        self._channels.setdefault(channel, set()).add(queue)
        try:
            yield queue
        finally:
            subscribers = self._channels.get(channel)
            if subscribers is not None:
                subscribers.discard(queue)
                if not subscribers:
                    del self._channels[channel]

    def subscriber_count(self, channel: str) -> int:
        return len(self._channels.get(channel, ()))


live_monitor_broker = LiveMonitorBroker()


def patient_stream_channel(patient_id: str) -> str:
    return f"patient_stream_{patient_id}"
