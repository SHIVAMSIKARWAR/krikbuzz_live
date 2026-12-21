"""Realtime WebSocket fan-out hub with ordered replay and optional Redis Pub/Sub (G1)."""

import asyncio
import json
import logging
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set

from fastapi import WebSocket

from . import config

logger = logging.getLogger("krikbuzz.hub")


class ClientConnection:
    """Wraps a single WebSocket with a non-blocking send queue and seq tracking."""

    def __init__(self, websocket: WebSocket, match_id: str, since: int = 0):
        self.websocket = websocket
        self.match_id = match_id
        self.last_seq = since
        self.queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=500)
        self.writer_task: Optional[asyncio.Task] = None
        self.closed = False

    def enqueue(self, payload: Dict[str, Any]) -> None:
        if self.closed:
            return
        # Deduplicate sequenced ball events already sent during replay
        if payload.get("type") == "ball":
            seq = int(payload.get("seq", 0))
            if seq <= self.last_seq:
                return
            self.last_seq = seq
        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            # Drop oldest non-ball event or disconnect extremely slow client cleanly
            try:
                self.queue.get_nowait()
                self.queue.put_nowait(payload)
            except Exception:
                self.closed = True

    async def writer_loop(self) -> None:
        try:
            while not self.closed:
                msg = await self.queue.get()
                await self.websocket.send_text(json.dumps(msg))
        except Exception:
            self.closed = True


class MatchHub:
    """Manages per-match WebSocket subscribers and optional Redis pub/sub bridge."""

    def __init__(self) -> None:
        self._rooms: Dict[str, Set[ClientConnection]] = defaultdict(set)
        self._redis = None
        self._pubsub_task: Optional[asyncio.Task] = None

    async def start_redis_if_configured(self) -> None:
        if not config.REDIS_URL:
            return
        try:
            import redis.asyncio as aioredis  # type: ignore

            self._redis = aioredis.from_url(config.REDIS_URL, decode_responses=True)
            pubsub = self._redis.pubsub()
            await pubsub.psubscribe("krikbuzz:match:*")

            async def _listen() -> None:
                async for message in pubsub.listen():
                    if message.get("type") != "pmessage":
                        continue
                    try:
                        envelope = json.loads(message["data"])
                        if envelope.get("origin") == config.INSTANCE_ID:
                            continue
                        match_id = envelope["match_id"]
                        await self._local_broadcast(match_id, envelope["payload"])
                    except Exception as exc:
                        logger.warning("Redis pubsub parse error: %s", exc)

            self._pubsub_task = asyncio.create_task(_listen())
            logger.info("Redis pub/sub bridge active on %s", config.REDIS_URL)
        except Exception as exc:
            logger.warning("Redis unavailable (%s); using in-process hub", exc)
            self._redis = None

    async def stop(self) -> None:
        if self._pubsub_task:
            self._pubsub_task.cancel()
        if self._redis:
            try:
                await self._redis.aclose()
            except Exception:
                pass

    def register(self, match_id: str, client: ClientConnection) -> None:
        self._rooms[match_id].add(client)

    def unregister(self, match_id: str, client: ClientConnection) -> None:
        client.closed = True
        if client.writer_task:
            client.writer_task.cancel()
        room = self._rooms.get(match_id)
        if room:
            room.discard(client)
            if not room:
                self._rooms.pop(match_id, None)

    def subscriber_count(self, match_id: str) -> int:
        return len(self._rooms.get(match_id, ()))

    async def _local_broadcast(self, match_id: str, payload: Dict[str, Any]) -> None:
        room = list(self._rooms.get(match_id, ()))
        dead: List[ClientConnection] = []
        for client in room:
            if client.closed:
                dead.append(client)
                continue
            client.enqueue(payload)
        for client in dead:
            self.unregister(match_id, client)

    async def broadcast(self, match_id: str, payload: Dict[str, Any]) -> None:
        await self._local_broadcast(match_id, payload)
        if self._redis is not None:
            try:
                envelope = {
                    "origin": config.INSTANCE_ID,
                    "match_id": match_id,
                    "payload": payload,
                }
                await self._redis.publish(
                    f"krikbuzz:match:{match_id}", json.dumps(envelope)
                )
            except Exception as exc:
                logger.warning("Redis publish failed: %s", exc)


hub = MatchHub()
