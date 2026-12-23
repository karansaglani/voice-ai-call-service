"""Streaming energy VAD and SmartTurnGate endpointing processor."""

from dataclasses import dataclass
from typing import List, Optional

from ..domain.models import AudioChunk, EndOfTurnState
from ..ports.interfaces import TurnAnalyzer
from .audio import pcm16_rms


@dataclass
class VADEvent:
    kind: str  # "speech_start" | "speech_stop"
    timestamp_ms: float
    wait_ms: float = 0.0
    held_reason: Optional[str] = None


class HeuristicTurnAnalyzer:
    """Local deterministic turn analyzer (swap with ONNX SmartTurn v3 in production)."""

    async def analyze_end_of_turn(self, last_meta_incomplete: bool) -> EndOfTurnState:
        return EndOfTurnState.INCOMPLETE if last_meta_incomplete else EndOfTurnState.COMPLETE


class EnergyVAD:
    """Debounced frame-level RMS energy VAD tuned for 16 kHz phone audio."""

    def __init__(
        self,
        energy_threshold: int = 450,
        start_frames: int = 3,
        stop_frames: int = 12,
        frame_duration_ms: int = 20,
    ) -> None:
        self.energy_threshold = energy_threshold
        self.start_frames = start_frames
        self.stop_frames = stop_frames
        self.frame_duration_ms = frame_duration_ms
        self._in_speech = False
        self._active_streak = 0
        self._silence_streak = 0
        self.last_meta_incomplete = False

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def process(self, chunk: AudioChunk) -> List[VADEvent]:
        events: List[VADEvent] = []
        rms = pcm16_rms(chunk.pcm16)
        is_voiced = rms >= self.energy_threshold

        if is_voiced:
            if chunk.meta_text is not None:
                self.last_meta_incomplete = chunk.meta_incomplete
            self._active_streak += 1
            self._silence_streak = 0
            if not self._in_speech and self._active_streak >= self.start_frames:
                self._in_speech = True
                events.append(VADEvent(kind="speech_start", timestamp_ms=chunk.timestamp_ms))
        else:
            self._active_streak = 0
            if self._in_speech:
                self._silence_streak += 1
                if self._silence_streak >= self.stop_frames:
                    self._in_speech = False
                    wait_ms = float(self._silence_streak * self.frame_duration_ms)
                    self._silence_streak = 0
                    events.append(
                        VADEvent(kind="speech_stop", timestamp_ms=chunk.timestamp_ms, wait_ms=wait_ms)
                    )
        return events


class SmartTurnGate:
    """Holds VAD speech_stop events when the caller appears to have paused mid-sentence."""

    def __init__(self, analyzer: TurnAnalyzer, max_hold_secs: float = 1.5) -> None:
        self._analyzer = analyzer
        self._max_hold_secs = max_hold_secs
        self._held_event: Optional[VADEvent] = None
        self._held_since_ms: float = 0.0
        self.holds_started = 0
        self.holds_discarded_on_resume = 0
        self.holds_released_on_timeout = 0

    @property
    def is_holding(self) -> bool:
        return self._held_event is not None

    async def handle_event(
        self, event: VADEvent, last_meta_incomplete: bool = False
    ) -> Optional[VADEvent]:
        if event.kind == "speech_start":
            if self._held_event is not None:
                self._held_event = None
                self.holds_discarded_on_resume += 1
            return event

        if event.kind == "speech_stop":
            try:
                state = await self._analyzer.analyze_end_of_turn(last_meta_incomplete)
            except Exception:
                state = EndOfTurnState.COMPLETE

            if state == EndOfTurnState.COMPLETE:
                return event

            self._held_event = event
            self._held_since_ms = event.timestamp_ms
            self.holds_started += 1
            return None

        return event

    def check_timeout(self, current_ts_ms: float) -> Optional[VADEvent]:
        if self._held_event is None:
            return None
        elapsed_ms = current_ts_ms - self._held_since_ms
        if elapsed_ms >= self._max_hold_secs * 1000.0:
            evt = self._held_event
            self._held_event = None
            self.holds_released_on_timeout += 1
            return VADEvent(
                kind="speech_stop",
                timestamp_ms=current_ts_ms,
                wait_ms=evt.wait_ms + elapsed_ms,
                held_reason="smart_turn_timeout",
            )
        return None
