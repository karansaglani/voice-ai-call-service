"""Self-healing streaming STT wrapper with bounded reconnect and audio replay."""

import asyncio
from collections import deque
from typing import Deque, List, Optional

from ..domain.models import AudioChunk, TranscriptResult


class STTConnectionDropped(RuntimeError):
    """Raised by an STT transport when its streaming socket closes mid-call."""


class ReconnectingSTTService:
    """Buffers audio across transient socket drops and replays after reconnect."""

    def __init__(
        self,
        max_reconnect_attempts: int = 3,
        base_delay_secs: float = 0.05,
        max_buffer_chunks: int = 500,
    ) -> None:
        self.max_reconnect_attempts = max_reconnect_attempts
        self.base_delay_secs = base_delay_secs
        self._buffer: Deque[AudioChunk] = deque(maxlen=max_buffer_chunks)
        self._connected = True
        self._drop_remaining = 0
        self._pending_texts: List[str] = []
        self._replayed_flag = False
        self.reconnect_count = 0
        self.reconnect_failures = 0
        self.chunks_replayed = 0
        self.chunks_sent = 0
        self.swallowed_errors = 0

    @property
    def is_connected(self) -> bool:
        return self._connected

    def inject_drop(self, fail_connect_times: int = 0) -> None:
        self._connected = False
        self._drop_remaining = fail_connect_times

    async def send_audio(self, chunk: AudioChunk) -> None:
        if not self._connected:
            self.swallowed_errors += 1
            self._buffer.append(chunk)
            await self._try_reconnect()
            if not self._connected:
                return

        if self._buffer:
            self._replayed_flag = True
            while self._buffer:
                buffered = self._buffer.popleft()
                self._ingest(buffered)
                self.chunks_replayed += 1

        self._ingest(chunk)

    def _ingest(self, chunk: AudioChunk) -> None:
        self.chunks_sent += 1
        if chunk.meta_text:
            self._pending_texts.append(chunk.meta_text)

    async def _try_reconnect(self) -> bool:
        for attempt in range(1, self.max_reconnect_attempts + 1):
            await asyncio.sleep(min(self.base_delay_secs * attempt, 0.25))
            if self._drop_remaining > 0:
                self._drop_remaining -= 1
                continue
            self._connected = True
            self.reconnect_count += 1
            return True
        self.reconnect_failures += 1
        return False

    async def finalize_utterance(self, simulated_stt_ms: float = 160.0) -> Optional[TranscriptResult]:
        if not self._pending_texts:
            return None
        text = " ".join(part.strip() for part in self._pending_texts if part.strip())
        self._pending_texts.clear()
        replayed = self._replayed_flag
        self._replayed_flag = False
        if not text:
            return None
        return TranscriptResult(
            text=text,
            is_final=True,
            confidence=0.96,
            latency_ms=simulated_stt_ms,
            replayed_after_reconnect=replayed,
        )
