"""In-memory asyncio.Queue pub/sub event bus for SSE streaming."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, AsyncGenerator

logger = logging.getLogger(__name__)


MAX_SSE_SUBSCRIBERS = 100


class EventBus:
    """Thread-safe pub/sub event bus broadcasting JSON events to SSE subscribers."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Bind the main FastAPI asyncio event loop for thread-safe publishing."""
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[str]:
        """Register a new SSE client queue (bounded to prevent memory exhaustion)."""
        if len(self._subscribers) >= MAX_SSE_SUBSCRIBERS:
            raise RuntimeError("Too many active SSE subscribers")
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        """Remove an SSE client queue."""
        self._subscribers.discard(q)

    def _enqueue_all(self, payload_str: str) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload_str)
            except asyncio.QueueFull:
                logger.warning("Dropping SSE event for slow subscriber")

    def publish_sync(self, event_type: str, incident_id: str, data: dict[str, Any]) -> None:
        """Publish an event from synchronous worker threads or async context."""
        envelope = {
            "type": event_type,
            "incident_id": incident_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
        payload_str = json.dumps(envelope)

        if self._loop and self._loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None

            if running is self._loop:
                self._enqueue_all(payload_str)
            else:
                self._loop.call_soon_threadsafe(self._enqueue_all, payload_str)
        else:
            self._enqueue_all(payload_str)

    async def publish(self, event_type: str, incident_id: str, data: dict[str, Any]) -> None:
        """Async helper to publish an event."""
        self.publish_sync(event_type, incident_id, data)

    async def stream(self) -> AsyncGenerator[str, None]:
        """Yield formatted SSE frames for a connected client."""
        q = self.subscribe()
        try:
            yield f"data: {json.dumps({'type': 'connected', 'incident_id': '', 'timestamp': datetime.now(timezone.utc).isoformat(), 'data': {'message': 'SSE stream connected'}})}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self.unsubscribe(q)


event_bus = EventBus()
