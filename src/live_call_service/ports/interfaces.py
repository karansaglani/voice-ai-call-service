"""Protocol contracts enabling drop-in replacement of local adapters with cloud services.

Production swap targets:
- CallStateStore  -> Redis / Valkey (atomic INCR/SET with TTL for horizontal scaling)
- TurnAnalyzer    -> ONNX SmartTurn v3 model
- SynthFn         -> Sarvam / ElevenLabs streaming TTS
- AgentDeskSender -> CRM / Amazon Connect / Genesys warm-transfer webhook
- AuditSink       -> Async queue -> S3 / KMS-encrypted object store / SIEM
"""

from typing import Awaitable, Callable, List, Protocol, Tuple

from ..domain.models import CallResult, EndOfTurnState, TransferPayload

SynthFn = Callable[[str], Awaitable[List[bytes]]]
AgentDeskSender = Callable[[TransferPayload], bool]


class CallStateStore(Protocol):
    """Atomic active-call slot store supporting TTL expiry of stale calls."""

    def try_acquire(self, call_id: str, max_concurrent: int, ttl_secs: float) -> Tuple[bool, str]:
        """Attempt to reserve a slot; returns (acquired, reason)."""
        ...

    def release(self, call_id: str) -> None:
        """Release an active call slot (idempotent)."""
        ...

    def active_count(self) -> int:
        """Current count of unexpired active calls."""
        ...

    def stats(self) -> Tuple[int, int, int]:
        """Returns (active, total_accepted, total_rejected)."""
        ...


class TurnAnalyzer(Protocol):
    async def analyze_end_of_turn(self, last_meta_incomplete: bool) -> EndOfTurnState:
        ...


class AuditSink(Protocol):
    def write(self, result: CallResult) -> None:
        ...
