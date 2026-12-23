"""Shared domain data models, pipeline frames, and call state types."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class CallDirection(str, Enum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class AMDResult(str, Enum):
    """Answering Machine Detection result for outbound calls."""

    HUMAN = "human"
    VOICEMAIL = "voicemail"
    UNKNOWN = "unknown"


@dataclass
class OutboundPolicyContext:
    """Caller-level eligibility facts checked before placing any outbound call."""

    has_prior_consent: bool
    on_dnc_list: bool
    caller_timezone: str
    local_hour: int
    attempts_last_7_days: int = 0


class CallState(str, Enum):
    GREETING = "greeting"
    VERIFY_IDENTITY = "verify_identity"
    DISCLOSURE = "disclosure"
    ACTIVE = "active"
    TRANSFER_PENDING = "transfer_pending"
    TRANSFERRED = "transferred"
    ENDED = "ended"


class EndOfTurnState(str, Enum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


class TransferMode(str, Enum):
    COLD = "cold"
    WARM = "warm"


class TransferReason(str, Enum):
    CALLER_REQUESTED_AGENT = "caller_requested_agent"
    DISPUTE = "dispute"
    CEASE_AND_DESIST = "cease_and_desist"
    REPEATED_FALLBACK = "repeated_fallback"
    WRONG_PARTY_CALLBACK = "wrong_party_callback"
    COMPLIANCE_ESCALATION = "compliance_escalation"


@dataclass
class AudioChunk:
    """Raw PCM16 audio chunk inside the pipeline."""

    pcm16: bytes
    sample_rate: int
    timestamp_ms: float
    meta_text: Optional[str] = None
    meta_incomplete: bool = False


@dataclass
class MediaPacket:
    """Inbound telephony packet (8 kHz G.711 mu-law, matching Twilio/RTP 20 ms frames)."""

    sequence_number: int
    timestamp_ms: float
    payload_ulaw: bytes
    meta_text: Optional[str] = None
    meta_incomplete: bool = False


@dataclass
class TranscriptResult:
    text: str
    is_final: bool = True
    confidence: float = 0.95
    latency_ms: float = 0.0
    replayed_after_reconnect: bool = False


@dataclass
class TurnLatency:
    turn_index: int
    vad_wait_ms: float
    stt_final_ms: float
    orchestrator_ttft_ms: float
    tts_ttfb_ms: float
    transport_ms: float
    tts_cache_hit: bool = False
    barge_in_interrupted: bool = False

    @property
    def total_v2v_ms(self) -> float:
        return round(
            self.vad_wait_ms
            + self.stt_final_ms
            + self.orchestrator_ttft_ms
            + self.tts_ttfb_ms
            + self.transport_ms,
            2,
        )


@dataclass
class TransferPayload:
    call_id: str
    mode: TransferMode
    reason: TransferReason
    target_sip_uri: str
    verified_identity: bool
    mini_miranda_delivered: bool
    account_ref: str
    caller_name: str
    summary: str
    recent_transcript: List[Dict[str, str]]
    sip_headers: Dict[str, str] = field(default_factory=dict)
    direction: CallDirection = CallDirection.INBOUND


@dataclass
class TransferResult:
    ok: bool
    mode: TransferMode
    target_sip_uri: str
    attempts: int
    used_fallback_queue: bool = False
    sip_message: str = ""
    twiml: str = ""
    error: Optional[str] = None
    payload: Optional[TransferPayload] = None


@dataclass
class AccountContext:
    """Minimal receivables account metadata passed from CRM/dialer."""

    account_ref: str
    debtor_first_name: str
    debtor_full_name: str
    dob_last4_or_zip: str
    balance_due_usd: float
    creditor_name: str = "Metro Telecom Services"


@dataclass
class CallEvent:
    event_type: str
    timestamp_ms: float
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CallResult:
    call_id: str
    final_state: CallState
    transcript: List[Dict[str, str]]
    latencies: List[TurnLatency]
    events: List[CallEvent]
    transfer: Optional[TransferResult] = None
    compliance: Dict[str, bool] = field(default_factory=dict)
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    direction: CallDirection = CallDirection.INBOUND
    amd_result: Optional[AMDResult] = None
