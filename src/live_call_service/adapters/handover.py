"""Cold (SIP REFER / TwiML) and warm (CRM context JSON + fallback queue) call handover."""

import threading
from typing import Dict, List, Optional

from ..core.config import ServiceConfig
from ..core.security import escape_xml, sanitize_sip_header_value, validate_sip_uri
from ..domain.models import (
    AccountContext,
    CallDirection,
    TransferMode,
    TransferPayload,
    TransferReason,
    TransferResult,
)
from ..ports.interfaces import AgentDeskSender


def build_transfer_summary(
    account: AccountContext,
    reason: TransferReason,
    verified: bool,
    mini_miranda: bool,
    transcript: List[Dict[str, str]],
) -> str:
    last_caller = next(
        (t["text"] for t in reversed(transcript) if t.get("role") == "caller"), ""
    )
    status = "verified" if verified else "unverified"
    mm = "delivered" if mini_miranda else "NOT yet delivered"
    snippet = f' Last caller utterance: "{last_caller}".' if last_caller else ""
    return (
        f"Account {account.account_ref} ({status}, Mini-Miranda {mm}). "
        f"Escalation reason: {reason.value}.{snippet}"
    )


def build_sip_refer(call_id: str, target_sip_uri: str, reason: TransferReason) -> str:
    safe_call_id = sanitize_sip_header_value(call_id)
    safe_target = validate_sip_uri(target_sip_uri)
    safe_reason = sanitize_sip_header_value(reason.value)
    return (
        "REFER sip:caller@pstn-gateway SIP/2.0\r\n"
        f"Call-ID: {safe_call_id}\r\n"
        f"Refer-To: <{safe_target}>\r\n"
        f"X-Demo-Transfer-Reason: {safe_reason}\r\n"
    )


def build_transfer_twiml(target_sip_uri: str, reason: TransferReason) -> str:
    safe_target = validate_sip_uri(target_sip_uri)
    safe_reason = sanitize_sip_header_value(reason.value)
    return (
        "<Response>"
        f'<Dial><Sip>{escape_xml(safe_target)}?X-Reason={escape_xml(safe_reason)}</Sip></Dial>'
        "</Response>"
    )


class HandoverManager:
    """Thread-safe handover executor with bounded retries and cold fallback routing."""

    def __init__(
        self,
        config: ServiceConfig,
        agent_desk_sender: Optional[AgentDeskSender] = None,
    ) -> None:
        self.config = config
        self._agent_desk_sender = agent_desk_sender or (lambda payload: True)
        self._lock = threading.Lock()
        self.received_warm_payloads: List[TransferPayload] = []

    def execute_transfer(
        self,
        *,
        call_id: str,
        account: AccountContext,
        mode: TransferMode,
        reason: TransferReason,
        verified_identity: bool,
        mini_miranda_delivered: bool,
        transcript: List[Dict[str, str]],
        direction: CallDirection = CallDirection.INBOUND,
    ) -> TransferResult:
        target = self.config.agent_queue_sip_uri
        fallback = self.config.fallback_queue_sip_uri
        payload = TransferPayload(
            call_id=call_id,
            mode=mode,
            reason=reason,
            target_sip_uri=target,
            verified_identity=verified_identity,
            mini_miranda_delivered=mini_miranda_delivered,
            account_ref=account.account_ref,
            caller_name=account.debtor_full_name if verified_identity else "UNVERIFIED",
            summary=build_transfer_summary(
                account, reason, verified_identity, mini_miranda_delivered, transcript
            ),
            recent_transcript=transcript[-6:],
            sip_headers={
                "X-Demo-Call-ID": call_id,
                "X-Demo-Direction": direction.value,
                "X-Demo-Reason": reason.value,
                "X-Demo-Verified": str(verified_identity).lower(),
                "X-Demo-Mini-Miranda": str(mini_miranda_delivered).lower(),
            },
            direction=direction,
        )

        if mode == TransferMode.COLD:
            return TransferResult(
                ok=True,
                mode=mode,
                target_sip_uri=target,
                attempts=1,
                sip_message=build_sip_refer(call_id, target, reason),
                twiml=build_transfer_twiml(target, reason),
                payload=payload,
            )

        last_error: Optional[str] = None
        attempts = 0
        for _ in range(max(1, self.config.transfer_webhook_retries)):
            attempts += 1
            try:
                if self._agent_desk_sender(payload):
                    with self._lock:
                        self.received_warm_payloads.append(payload)
                    return TransferResult(
                        ok=True,
                        mode=mode,
                        target_sip_uri=target,
                        attempts=attempts,
                        sip_message=build_sip_refer(call_id, target, reason),
                        twiml=build_transfer_twiml(target, reason),
                        payload=payload,
                    )
                last_error = "agent_desk_rejected"
            except Exception as exc:
                last_error = str(exc)

        return TransferResult(
            ok=False,
            mode=TransferMode.COLD,
            target_sip_uri=fallback,
            attempts=attempts,
            used_fallback_queue=True,
            sip_message=build_sip_refer(call_id, fallback, reason),
            twiml=build_transfer_twiml(fallback, reason),
            error=last_error,
            payload=payload,
        )
