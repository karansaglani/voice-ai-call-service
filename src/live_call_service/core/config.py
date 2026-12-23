"""Validated runtime configuration for the Demo live-call-service."""

from dataclasses import dataclass, field
import os


def _parse_int(name: str, default: str, minimum: int = 1) -> int:
    raw = os.environ.get(name, default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"Environment variable {name} must be >= {minimum}, got {value}")
    return value


def _parse_float(name: str, default: str, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, default)
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a number, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"Environment variable {name} must be >= {minimum}, got {value}")
    return value


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ServiceConfig:
    """Immutable, validated settings for telephony, pipeline, compliance, and handover."""

    # Telephony / Audio
    pstn_sample_rate: int = 8000
    internal_sample_rate: int = 16000
    frame_duration_ms: int = 20
    max_concurrent_calls: int = 50
    call_ttl_secs: float = 3600.0
    sip_domain: str = "sip.demo.local"
    agent_queue_sip_uri: str = "sip:collections-human@demo.local"
    fallback_queue_sip_uri: str = "sip:collections-fallback@demo.local"

    # Outbound Compliance (TCPA / FDCPA Reg F defaults)
    outbound_allowed_start_hour: int = 8    # 8 AM caller local time
    outbound_allowed_end_hour: int = 21     # 9 PM caller local time (exclusive)
    outbound_max_attempts_per_7_days: int = 7
    outbound_from_number: str = "+15550009999"

    # HTTP Control Plane & Security
    http_host: str = "127.0.0.1"
    http_port: int = 8080
    http_max_body_bytes: int = 65_536       # 64 KiB cap for JSON control-plane APIs
    http_socket_timeout_secs: float = 10.0  # Slowloris protection
    http_rate_limit_per_min: int = 120
    api_key: str = ""                       # Set API_KEY to enforce auth on mutating endpoints
    require_auth: bool = False              # Fail-closed when True even if API_KEY is unset
    agent_desk_history_max: int = 200

    # VAD & Smart Turn
    vad_energy_threshold: int = 450
    vad_start_frames: int = 3       # 60 ms speech onset debounce
    vad_stop_frames: int = 12       # 240 ms silence (demo; prod ~500-700 ms)
    smart_turn_max_hold_secs: float = 1.5
    barge_in_enabled: bool = True

    # STT Resilience
    stt_reconnect_attempts: int = 3
    stt_reconnect_base_delay_secs: float = 0.05
    stt_max_buffer_chunks: int = 500

    # TTS & Diagnostics
    tts_cache_max: int = 24
    tts_silence_peak_threshold: int = 10

    # Compliance & Handover
    max_fallback_turns: int = 2
    transfer_webhook_retries: int = 2
    company_name: str = "Demo Resource Management"
    redact_pii_in_logs: bool = True

    # Latency SLA Targets (milliseconds)
    v2v_target_p95_ms: float = 1200.0

    # Observability / Audit
    log_level: str = "INFO"
    audit_log_path: str = field(default_factory=lambda: os.environ.get("AUDIT_LOG_PATH", ""))

    def __post_init__(self) -> None:
        if self.pstn_sample_rate <= 0 or self.internal_sample_rate <= 0:
            raise ValueError("Sample rates must be positive integers")
        if self.frame_duration_ms <= 0:
            raise ValueError("frame_duration_ms must be > 0")
        if self.max_concurrent_calls < 1:
            raise ValueError("max_concurrent_calls must be >= 1")
        if self.call_ttl_secs <= 0:
            raise ValueError("call_ttl_secs must be > 0")
        if self.http_max_body_bytes < 1024:
            raise ValueError("http_max_body_bytes must be >= 1024")
        if self.http_socket_timeout_secs <= 0:
            raise ValueError("http_socket_timeout_secs must be > 0")
        if self.http_rate_limit_per_min < 1:
            raise ValueError("http_rate_limit_per_min must be >= 1")
        if self.require_auth and not self.api_key:
            raise ValueError("API_KEY must be set when REQUIRE_AUTH=true")
        if self.vad_start_frames < 1 or self.vad_stop_frames < 1:
            raise ValueError("VAD frame counts must be >= 1")
        if self.stt_reconnect_attempts < 1:
            raise ValueError("stt_reconnect_attempts must be >= 1")
        if self.tts_cache_max < 1:
            raise ValueError("tts_cache_max must be >= 1")
        if self.transfer_webhook_retries < 1:
            raise ValueError("transfer_webhook_retries must be >= 1")
        if self.v2v_target_p95_ms <= 0:
            raise ValueError("v2v_target_p95_ms must be > 0")
        if not (0 <= self.outbound_allowed_start_hour < self.outbound_allowed_end_hour <= 24):
            raise ValueError("outbound calling hours must satisfy 0 <= start < end <= 24")
        if self.outbound_max_attempts_per_7_days < 1:
            raise ValueError("outbound_max_attempts_per_7_days must be >= 1")

    @classmethod
    def from_env(cls) -> "ServiceConfig":
        """Build validated configuration from environment variables."""
        return cls(
            max_concurrent_calls=_parse_int("MAX_CONCURRENT_CALLS", "50", minimum=1),
            call_ttl_secs=_parse_float("CALL_TTL_SECS", "3600.0", minimum=1.0),
            sip_domain=os.environ.get("SIP_DOMAIN", "sip.demo.local"),
            agent_queue_sip_uri=os.environ.get(
                "AGENT_QUEUE_SIP_URI", "sip:collections-human@demo.local"
            ),
            fallback_queue_sip_uri=os.environ.get(
                "FALLBACK_QUEUE_SIP_URI", "sip:collections-fallback@demo.local"
            ),
            outbound_allowed_start_hour=_parse_int("OUTBOUND_ALLOWED_START_HOUR", "8", minimum=0),
            outbound_allowed_end_hour=_parse_int("OUTBOUND_ALLOWED_END_HOUR", "21", minimum=1),
            outbound_max_attempts_per_7_days=_parse_int(
                "OUTBOUND_MAX_ATTEMPTS_PER_7_DAYS", "7", minimum=1
            ),
            outbound_from_number=os.environ.get("OUTBOUND_FROM_NUMBER", "+15550009999"),
            http_host=os.environ.get("HTTP_HOST", "127.0.0.1"),
            http_port=_parse_int("HTTP_PORT", "8080", minimum=1),
            http_max_body_bytes=_parse_int("HTTP_MAX_BODY_BYTES", "65536", minimum=1024),
            http_socket_timeout_secs=_parse_float("HTTP_SOCKET_TIMEOUT_SECS", "10.0", minimum=0.5),
            http_rate_limit_per_min=_parse_int("HTTP_RATE_LIMIT_PER_MIN", "120", minimum=1),
            api_key=os.environ.get("API_KEY", ""),
            require_auth=_parse_bool("REQUIRE_AUTH", False),
            vad_stop_frames=_parse_int("VAD_STOP_FRAMES", "12", minimum=1),
            smart_turn_max_hold_secs=_parse_float("SMART_TURN_MAX_HOLD_SECS", "1.5", minimum=0.0),
            barge_in_enabled=_parse_bool("BARGE_IN_ENABLED", True),
            stt_reconnect_attempts=_parse_int("STT_RECONNECT_ATTEMPTS", "3", minimum=1),
            redact_pii_in_logs=_parse_bool("REDACT_PII_IN_LOGS", True),
            v2v_target_p95_ms=_parse_float("V2V_TARGET_P95_MS", "1200.0", minimum=1.0),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
            audit_log_path=os.environ.get("AUDIT_LOG_PATH", ""),
        )
