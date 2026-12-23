"""Sentence-level TTS cache, pre-synth interceptor, and silent-audio guard."""

from collections import OrderedDict
from dataclasses import dataclass
from typing import List, Tuple

from ..ports.interfaces import SynthFn
from .audio import pcm16_peak, synth_tone_pcm16


@dataclass
class SynthesisResult:
    text: str
    audio_frames: List[bytes]
    ttfb_ms: float
    cache_hit: bool
    silent_audio_detected: bool


def split_sentences(text: str) -> List[str]:
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return []
    chunks: List[str] = []
    start = 0
    for idx, ch in enumerate(cleaned):
        if ch in ".!?":
            part = cleaned[start : idx + 1].strip()
            if part:
                chunks.append(part)
            start = idx + 1
    tail = cleaned[start:].strip()
    if tail:
        chunks.append(tail)
    return chunks


class TTSPreSynthCache:
    """LRU cache for verbatim compliance prompts (greeting, recording notice, Mini-Miranda)."""

    def __init__(
        self,
        synth_fn: SynthFn,
        cache_max: int = 24,
        silence_peak_threshold: int = 10,
        live_ttfb_ms: float = 190.0,
        cache_ttfb_ms: float = 2.0,
    ) -> None:
        self._synth_fn = synth_fn
        self._cache: "OrderedDict[str, List[bytes]]" = OrderedDict()
        self._cache_max = max(1, cache_max)
        self._silence_peak_threshold = silence_peak_threshold
        self._live_ttfb_ms = live_ttfb_ms
        self._cache_ttfb_ms = cache_ttfb_ms
        self.hits = 0
        self.misses = 0
        self.silent_audio_alerts = 0

    @staticmethod
    def _key(text: str) -> str:
        return " ".join((text or "").split()).strip()

    async def prewarm(self, text: str) -> bool:
        key = self._key(text)
        if not key or key in self._cache:
            return False
        frames = await self._synth_fn(key)
        if not frames:
            return False
        self._cache[key] = frames
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_max:
            self._cache.popitem(last=False)
        return True

    async def synthesize(self, text: str) -> SynthesisResult:
        key = self._key(text)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            self.hits += 1
            frames = cached
            ttfb_ms = self._cache_ttfb_ms
            hit = True
        else:
            self.misses += 1
            frames = []
            for sentence in split_sentences(key):
                frames.extend(await self._synth_fn(sentence))
            ttfb_ms = self._live_ttfb_ms
            hit = False

        peak = max((pcm16_peak(f) for f in frames), default=0)
        is_silent = peak < self._silence_peak_threshold
        if is_silent:
            self.silent_audio_alerts += 1

        return SynthesisResult(
            text=key,
            audio_frames=frames,
            ttfb_ms=ttfb_ms,
            cache_hit=hit,
            silent_audio_detected=is_silent,
        )


async def default_demo_synth(text: str) -> List[bytes]:
    duration_ms = max(200, min(1400, len(text) * 18))
    pcm = synth_tone_pcm16(duration_ms=duration_ms, sample_rate=16000, freq_hz=510.0, amplitude=7000)
    chunk_size = 640
    return [pcm[i : i + chunk_size] for i in range(0, len(pcm), chunk_size)]


def check_audio_not_silent(frames: List[bytes], peak_threshold: int = 10) -> Tuple[bool, int]:
    max_peak = max((pcm16_peak(f) for f in frames), default=0)
    return (max_peak >= peak_threshold, max_peak)
