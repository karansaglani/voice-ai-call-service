"""Real G.711 mu-law <-> 16 kHz PCM16 telephony audio utilities (stdlib audioop).

Note: `audioop` is built into Python 3.9–3.12 and removed in Python 3.13+.
For Python 3.13+, swap internals with `audioop-lts`, `numpy`, or `soxr`.
"""

import audioop
import math
import struct
from typing import List, Optional, Tuple

from ..domain.models import MediaPacket


class TelephonyCodec:
    """Stateful 8 kHz G.711 mu-law <-> 16 kHz PCM16 converter for one call."""

    def __init__(self, pstn_rate: int = 8000, internal_rate: int = 16000) -> None:
        self.pstn_rate = pstn_rate
        self.internal_rate = internal_rate
        self._in_rate_state: Optional[Tuple] = None
        self._out_rate_state: Optional[Tuple] = None

    def ulaw_to_pcm16_internal(self, payload_ulaw: bytes) -> bytes:
        if not payload_ulaw:
            return b""
        pcm8 = audioop.ulaw2lin(payload_ulaw, 2)
        if self.pstn_rate == self.internal_rate:
            return pcm8
        pcm16, self._in_rate_state = audioop.ratecv(
            pcm8, 2, 1, self.pstn_rate, self.internal_rate, self._in_rate_state
        )
        return pcm16

    def pcm16_internal_to_ulaw(self, pcm16: bytes) -> bytes:
        if not pcm16:
            return b""
        if self.internal_rate != self.pstn_rate:
            pcm8, self._out_rate_state = audioop.ratecv(
                pcm16, 2, 1, self.internal_rate, self.pstn_rate, self._out_rate_state
            )
        else:
            pcm8 = pcm16
        return audioop.lin2ulaw(pcm8, 2)


def pcm16_rms(pcm16: bytes) -> int:
    if not pcm16 or len(pcm16) < 2:
        return 0
    return audioop.rms(pcm16, 2)


def pcm16_peak(pcm16: bytes) -> int:
    if not pcm16 or len(pcm16) < 2:
        return 0
    return audioop.max(pcm16, 2)


def synth_tone_pcm16(
    duration_ms: int,
    sample_rate: int = 16000,
    freq_hz: float = 420.0,
    amplitude: int = 9000,
) -> bytes:
    num_samples = int(sample_rate * duration_ms / 1000)
    samples = [
        int(amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(num_samples)
    ]
    return struct.pack(f"<{num_samples}h", *samples)


def synth_silence_ulaw(duration_ms: int, sample_rate: int = 8000) -> bytes:
    pcm = b"\x00\x00" * int(sample_rate * duration_ms / 1000)
    return audioop.lin2ulaw(pcm, 2)


def make_ulaw_packets(
    segments: List[Tuple[str, int, Optional[str], bool]],
    start_seq: int = 1,
    start_ts_ms: float = 0.0,
    frame_ms: int = 20,
    pstn_rate: int = 8000,
) -> List[MediaPacket]:
    packets: List[MediaPacket] = []
    seq = start_seq
    ts = start_ts_ms
    samples_per_frame = int(pstn_rate * frame_ms / 1000)

    for kind, duration_ms, meta_text, meta_incomplete in segments:
        frames = max(1, duration_ms // frame_ms)
        for i in range(frames):
            if kind == "speech":
                pcm = _dual_tone_frame(samples_per_frame, pstn_rate, seq * frame_ms, 8500)
            elif kind == "noise":
                pcm = _dual_tone_frame(
                    samples_per_frame, pstn_rate, seq * frame_ms, 180, f1=120.0, f2=240.0
                )
            else:
                pcm = b"\x00\x00" * samples_per_frame

            ulaw = audioop.lin2ulaw(pcm, 2)
            is_last = i == frames - 1
            packets.append(
                MediaPacket(
                    sequence_number=seq,
                    timestamp_ms=ts,
                    payload_ulaw=ulaw,
                    meta_text=meta_text if (kind == "speech" and is_last) else None,
                    meta_incomplete=meta_incomplete if (kind == "speech" and is_last) else False,
                )
            )
            seq += 1
            ts += frame_ms
    return packets


def _dual_tone_frame(
    num_samples: int,
    sample_rate: int,
    offset_ms: float,
    amplitude: int,
    f1: float = 380.0,
    f2: float = 690.0,
) -> bytes:
    offset_sec = offset_ms / 1000.0
    samples = [
        int(
            amplitude
            * (
                0.6 * math.sin(2.0 * math.pi * f1 * (offset_sec + i / sample_rate))
                + 0.4 * math.sin(2.0 * math.pi * f2 * (offset_sec + i / sample_rate))
            )
        )
        for i in range(num_samples)
    ]
    return struct.pack(f"<{num_samples}h", *samples)
