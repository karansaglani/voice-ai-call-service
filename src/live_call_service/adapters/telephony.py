"""Telephony ingress: call admission control, SIP signaling helpers, and media-stream parsing."""

import base64
import json
import threading
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from ..core.config import ServiceConfig
from ..core.logging import get_logger
from ..core.security import (
    escape_xml,
    sanitize_sip_header_value,
    validate_call_id,
    validate_sip_uri,
    validate_sip_user,
    validate_ws_url,
)
from ..domain.models import CallDirection, MediaPacket, OutboundPolicyContext
from ..domain.outbound_policy import evaluate_outbound_eligibility
from ..ports.interfaces import CallStateStore
from .call_store import InMemoryCallStore

logger = get_logger(__name__)


@dataclass
class AdmissionDecision:
    accepted: bool
    call_id: str
    reason: str
    sip_response: str
    twiml: str = ""
    direction: CallDirection = CallDirection.INBOUND
    policy_blocked: bool = False
    carrier_payload: Optional[Dict[str, Any]] = None


class TelephonyGateway:
    """Thread-safe admission controller delegating call slots to a pluggable CallStateStore."""

    def __init__(
        self,
        config: ServiceConfig,
        call_store: Optional[CallStateStore] = None,
    ) -> None:
        self.config = config
        self._store: CallStateStore = call_store or InMemoryCallStore()
        self._degraded_lock = threading.Lock()
        self._degraded_mode = False

    @property
    def degraded_mode(self) -> bool:
        with self._degraded_lock:
            return self._degraded_mode

    @degraded_mode.setter
    def degraded_mode(self, value: bool) -> None:
        with self._degraded_lock:
            self._degraded_mode = bool(value)

    @property
    def active_count(self) -> int:
        return self._store.active_count()

    @property
    def total_accepted(self) -> int:
        return self._store.stats()[1]

    @property
    def total_rejected(self) -> int:
        return self._store.stats()[2]

    def admit_inbound_call(
        self, call_id: str, from_number: str = "+15550001111", ws_url: str = "wss://localhost/media"
    ) -> AdmissionDecision:
        safe_call_id = validate_call_id(call_id)
        safe_from = validate_sip_user(from_number)
        safe_ws_url = validate_ws_url(ws_url, allow_insecure_localhost=True)

        if self.degraded_mode:
            if isinstance(self._store, InMemoryCallStore):
                self._store.record_rejection()
            logger.warning(
                "call_rejected_degraded",
                extra={"call_id": safe_call_id, "fields": {"reason": "degraded_mode"}},
            )
            return self._reject_decision(safe_call_id, "degraded_mode")

        acquired, reason = self._store.try_acquire(
            safe_call_id, self.config.max_concurrent_calls, self.config.call_ttl_secs
        )
        if not acquired:
            logger.warning(
                "call_rejected_capacity",
                extra={"call_id": safe_call_id, "fields": {"reason": reason}},
            )
            return self._reject_decision(safe_call_id, reason)

        logger.info("call_admitted", extra={"call_id": safe_call_id, "fields": {"reason": reason}})
        return AdmissionDecision(
            accepted=True,
            call_id=safe_call_id,
            reason=reason,
            sip_response=self._build_sip_200_ok(safe_call_id, safe_from),
            twiml=self._build_stream_twiml(safe_ws_url, safe_call_id),
        )

    def initiate_outbound_call(
        self,
        call_id: str,
        to_number: str,
        policy: OutboundPolicyContext,
        ws_url: str = "wss://localhost/media",
    ) -> AdmissionDecision:
        """Check outbound compliance (DNC, consent, calling hours, 7-in-7) before dialing."""
        safe_call_id = validate_call_id(call_id)
        safe_to = validate_sip_user(to_number)
        safe_from = validate_sip_user(self.config.outbound_from_number)
        safe_ws_url = validate_ws_url(ws_url, allow_insecure_localhost=True)

        decision = evaluate_outbound_eligibility(policy, self.config)
        if not decision.allowed:
            logger.warning(
                "outbound_call_blocked_policy",
                extra={"call_id": safe_call_id, "fields": {"reason": decision.reason}},
            )
            return AdmissionDecision(
                accepted=False,
                call_id=safe_call_id,
                reason=decision.reason,
                sip_response="",
                twiml="",
                direction=CallDirection.OUTBOUND,
                policy_blocked=True,
            )

        if self.degraded_mode:
            if isinstance(self._store, InMemoryCallStore):
                self._store.record_rejection()
            logger.warning(
                "outbound_call_rejected_degraded",
                extra={"call_id": safe_call_id, "fields": {"reason": "degraded_mode"}},
            )
            return AdmissionDecision(
                accepted=False,
                call_id=safe_call_id,
                reason="degraded_mode",
                sip_response="",
                twiml="",
                direction=CallDirection.OUTBOUND,
            )

        acquired, reason = self._store.try_acquire(
            safe_call_id, self.config.max_concurrent_calls, self.config.call_ttl_secs
        )
        if not acquired:
            logger.warning(
                "outbound_call_rejected_capacity",
                extra={"call_id": safe_call_id, "fields": {"reason": reason}},
            )
            return AdmissionDecision(
                accepted=False,
                call_id=safe_call_id,
                reason=reason,
                sip_response="",
                twiml="",
                direction=CallDirection.OUTBOUND,
            )

        twiml = self._build_stream_twiml(safe_ws_url, safe_call_id)
        sip_invite = self._build_sip_invite(safe_call_id, safe_from, safe_to)
        carrier_payload = {
            "provider": "twilio_compatible",
            "from": safe_from,
            "to": safe_to,
            "machine_detection": "Enable",
            "status_callback_event": ["initiated", "ringing", "answered", "completed"],
            "twiml": twiml,
        }
        logger.info(
            "outbound_call_initiated",
            extra={"call_id": safe_call_id, "fields": {"reason": reason, "tz": policy.caller_timezone}},
        )
        return AdmissionDecision(
            accepted=True,
            call_id=safe_call_id,
            reason=reason,
            sip_response=sip_invite,
            twiml=twiml,
            direction=CallDirection.OUTBOUND,
            carrier_payload=carrier_payload,
        )

    def release_call(self, call_id: str) -> None:
        self._store.release(call_id)
        logger.info("call_released", extra={"call_id": call_id})

    def health_snapshot(self) -> Dict[str, Any]:
        active, accepted, rejected = self._store.stats()
        degraded = self.degraded_mode
        return {
            "status": "degraded" if degraded else "ok",
            "ready": (not degraded) and (active < self.config.max_concurrent_calls),
            "active_calls": active,
            "max_concurrent_calls": self.config.max_concurrent_calls,
            "total_accepted": accepted,
            "total_rejected": rejected,
        }

    def _reject_decision(self, call_id: str, reason: str) -> AdmissionDecision:
        safe_id = sanitize_sip_header_value(call_id)
        safe_reason = sanitize_sip_header_value(reason)
        safe_fallback = validate_sip_uri(self.config.fallback_queue_sip_uri)
        return AdmissionDecision(
            accepted=False,
            call_id=safe_id,
            reason=safe_reason,
            sip_response=(
                "SIP/2.0 302 Moved Temporarily\r\n"
                f"Call-ID: {safe_id}\r\n"
                f"Contact: <{safe_fallback}>\r\n"
                f"X-Demo-Fallback-Reason: {safe_reason}\r\n"
            ),
            twiml=(
                "<Response>"
                "<Say>Connecting you to a specialist.</Say>"
                f"<Dial><Sip>{escape_xml(safe_fallback)}</Sip></Dial>"
                "</Response>"
            ),
        )

    def _build_sip_200_ok(self, call_id: str, from_number: str) -> str:
        safe_id = sanitize_sip_header_value(call_id)
        safe_from = sanitize_sip_header_value(from_number)
        safe_domain = sanitize_sip_header_value(self.config.sip_domain)
        return (
            "SIP/2.0 200 OK\r\n"
            f"Call-ID: {safe_id}\r\n"
            f"From: <sip:{safe_from}@{safe_domain}>\r\n"
            f"To: <sip:ai-agent@{safe_domain}>\r\n"
            "Content-Type: application/sdp\r\n"
            "X-Audio-Codec: PCMU/8000\r\n"
        )

    def _build_sip_invite(self, call_id: str, from_number: str, to_number: str) -> str:
        safe_id = sanitize_sip_header_value(call_id)
        safe_from = sanitize_sip_header_value(from_number)
        safe_to = sanitize_sip_header_value(to_number)
        safe_domain = sanitize_sip_header_value(self.config.sip_domain)
        return (
            f"INVITE sip:{safe_to}@{safe_domain} SIP/2.0\r\n"
            f"Call-ID: {safe_id}\r\n"
            f"From: <sip:{safe_from}@{safe_domain}>\r\n"
            f"To: <sip:{safe_to}@{safe_domain}>\r\n"
            "Content-Type: application/sdp\r\n"
            "X-Audio-Codec: PCMU/8000\r\n"
            "X-Demo-Direction: outbound\r\n"
        )

    def _build_stream_twiml(self, ws_url: str, call_id: str) -> str:
        return (
            "<Response>"
            "<Connect>"
            f'<Stream url="{escape_xml(ws_url)}">'
            f'<Parameter name="call_id" value="{escape_xml(call_id)}"/>'
            "</Stream>"
            "</Connect>"
            "</Response>"
        )


def parse_twilio_media_event(raw_json: str) -> Tuple[str, Optional[MediaPacket], Dict[str, Any]]:
    msg = json.loads(raw_json)
    event = msg.get("event", "")
    if event == "media":
        media = msg.get("media", {})
        payload = base64.b64decode(media.get("payload", ""))
        pkt = MediaPacket(
            sequence_number=int(msg.get("sequenceNumber", 0)),
            timestamp_ms=float(media.get("timestamp", 0)),
            payload_ulaw=payload,
        )
        return event, pkt, {"stream_sid": msg.get("streamSid", "")}
    return event, None, msg


def encode_twilio_media_event(stream_sid: str, payload_ulaw: bytes, seq: int, timestamp_ms: float) -> str:
    return json.dumps(
        {
            "event": "media",
            "streamSid": stream_sid,
            "sequenceNumber": str(seq),
            "media": {
                "timestamp": str(int(timestamp_ms)),
                "payload": base64.b64encode(payload_ulaw).decode("ascii"),
            },
        }
    )
