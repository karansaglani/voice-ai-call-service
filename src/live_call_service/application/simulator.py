"""End-to-end call simulator exercising all 3 Demo first-year deliverables."""

import asyncio
import json
from typing import Any, Dict, List, Optional

from ..adapters.audit import JsonlAuditSink, NoopAuditSink
from ..adapters.audio import make_ulaw_packets
from ..adapters.handover import HandoverManager
from ..adapters.telephony import TelephonyGateway
from ..core.config import ServiceConfig
from ..core.metrics import summarize_latencies
from ..domain.models import (
    AccountContext,
    AMDResult,
    CallDirection,
    CallEvent,
    CallResult,
    CallState,
    OutboundPolicyContext,
    TransferMode,
)
from .pipeline import LiveCallPipeline

SCENARIOS = [
    "happy_path_payment",
    "mid_sentence_pause_smart_turn",
    "stt_drop_recovery",
    "dispute_warm_transfer",
    "cease_and_desist_before_rpc",
    "outbound_reminder_happy_path",
    "outbound_voicemail_limited_content",
    "outbound_blocked_tcpa_hours",
]


def _sample_account() -> AccountContext:
    return AccountContext(
        account_ref="CRM-88421",
        debtor_first_name="Priya",
        debtor_full_name="Priya Sharma",
        dob_last4_or_zip="4821",
        balance_due_usd=420.00,
        creditor_name="Metro Telecom Services",
    )


async def run_scenario(name: str, config: Optional[ServiceConfig] = None) -> CallResult:
    cfg = config or ServiceConfig()
    gateway = TelephonyGateway(cfg)
    handover = HandoverManager(cfg)
    pipeline = LiveCallPipeline(config=cfg, gateway=gateway, handover=handover)
    account = _sample_account()
    call_id = f"call-{name}"

    if name.startswith("outbound_"):
        if name == "outbound_blocked_tcpa_hours":
            policy = OutboundPolicyContext(
                has_prior_consent=True,
                on_dnc_list=False,
                caller_timezone="America/Chicago",
                local_hour=22,  # 10 PM — outside 8 AM–9 PM window
                attempts_last_7_days=1,
            )
            decision = gateway.initiate_outbound_call(call_id, "+15551234567", policy)
            result = CallResult(
                call_id=call_id,
                final_state=CallState.ENDED,
                transcript=[],
                latencies=[],
                events=[
                    CallEvent(
                        "outbound_blocked_policy",
                        0.0,
                        {"reason": decision.reason, "active_calls_after": gateway.active_count},
                    )
                ],
                compliance={
                    "recording_notice_delivered": False,
                    "verified_identity": False,
                    "mini_miranda_delivered": False,
                    "disclosure_never_before_rpc": True,
                    "voicemail_left": False,
                },
                diagnostics={
                    "outbound_ulaw_frames": 0,
                    "barge_ins": 0,
                    "smart_turn_holds": 0,
                    "smart_turn_resumes": 0,
                    "smart_turn_timeouts": 0,
                    "stt_reconnects": 0,
                    "stt_chunks_replayed": 0,
                    "stt_swallowed_errors": 0,
                    "tts_cache_hits": 0,
                    "tts_cache_misses": 0,
                    "tts_silent_audio_alerts": 0,
                    "policy_blocked": decision.policy_blocked,
                    "rejection_reason": decision.reason,
                    "latency_summary": summarize_latencies([], cfg.v2v_target_p95_ms),
                },
                direction=CallDirection.OUTBOUND,
            )
            sink = JsonlAuditSink(cfg.audit_log_path, cfg.redact_pii_in_logs, cfg.v2v_target_p95_ms) if cfg.audit_log_path else NoopAuditSink()
            sink.write(result, extra_pii_terms=(account.debtor_full_name, account.debtor_first_name, account.account_ref))
            return result

        policy = OutboundPolicyContext(
            has_prior_consent=True,
            on_dnc_list=False,
            caller_timezone="America/Chicago",
            local_hour=14,
            attempts_last_7_days=2,
        )
        decision = gateway.initiate_outbound_call(call_id, "+15551234567", policy)
        if not decision.accepted:
            raise RuntimeError(f"Outbound call rejected unexpectedly: {decision.reason}")

        if name == "outbound_voicemail_limited_content":
            return await pipeline.run_call(
                call_id=call_id,
                account=account,
                packets=[],
                direction=CallDirection.OUTBOUND,
                amd_result=AMDResult.VOICEMAIL,
            )

        if name == "outbound_reminder_happy_path":
            segments = [
                ("speech", 320, "Yes, this is Priya speaking", False),
                ("silence", 1800, None, False),
                ("speech", 340, "4821", False),
                ("silence", 1800, None, False),
                ("speech", 380, "Can we set up a payment plan?", False),
                ("silence", 3600, None, False),
                ("speech", 280, "Thank you, goodbye", False),
                ("silence", 400, None, False),
            ]
            return await pipeline.run_call(
                call_id=call_id,
                account=account,
                packets=make_ulaw_packets(segments),
                direction=CallDirection.OUTBOUND,
                amd_result=AMDResult.HUMAN,
            )

    decision = gateway.admit_inbound_call(call_id)
    if not decision.accepted:
        raise RuntimeError(f"Call rejected unexpectedly: {decision.reason}")

    if name == "happy_path_payment":
        segments = [
            ("noise", 120, None, False),
            ("speech", 320, "Yes, this is Priya speaking", False),
            ("silence", 1800, None, False),
            ("speech", 340, "My zip code ends in 4821", False),
            ("silence", 1800, None, False),
            ("speech", 380, "Can we set up a payment plan?", False),
            ("silence", 3600, None, False),
            ("speech", 280, "Thank you, goodbye", False),
            ("silence", 400, None, False),
        ]
        return await pipeline.run_call(
            call_id=call_id, account=account, packets=make_ulaw_packets(segments)
        )

    if name == "mid_sentence_pause_smart_turn":
        segments = [
            ("speech", 320, "Yes speaking", False),
            ("silence", 1800, None, False),
            ("speech", 300, "My zip code is", True),
            ("silence", 600, None, False),
            ("speech", 300, "4821", False),
            ("silence", 1800, None, False),
            ("speech", 320, "How much is my balance?", False),
            ("silence", 400, None, False),
        ]
        return await pipeline.run_call(
            call_id=call_id, account=account, packets=make_ulaw_packets(segments)
        )

    if name == "stt_drop_recovery":
        segments = [
            ("speech", 360, "Yes speaking", False),
            ("silence", 1800, None, False),
            ("speech", 360, "4821", False),
            ("silence", 1800, None, False),
            ("speech", 360, "Please connect me to a human agent", False),
            ("silence", 400, None, False),
        ]
        return await pipeline.run_call(
            call_id=call_id,
            account=account,
            packets=make_ulaw_packets(segments),
            stt_drop_at_seq=4,
            stt_drop_fail_connect_times=1,
            transfer_mode=TransferMode.WARM,
        )

    if name == "dispute_warm_transfer":
        segments = [
            ("speech", 320, "Yes this is Priya", False),
            ("silence", 400, None, False),
            ("speech", 320, "4821", False),
            ("silence", 1800, None, False),
            ("speech", 360, "I dispute this charge, I already paid", False),
            ("silence", 400, None, False),
        ]
        return await pipeline.run_call(
            call_id=call_id,
            account=account,
            packets=make_ulaw_packets(segments),
            transfer_mode=TransferMode.WARM,
        )

    if name == "cease_and_desist_before_rpc":
        segments = [
            ("speech", 380, "Stop calling me, talk to my lawyer", False),
            ("silence", 400, None, False),
        ]
        return await pipeline.run_call(
            call_id=call_id,
            account=account,
            packets=make_ulaw_packets(segments),
            transfer_mode=TransferMode.WARM,
        )

    raise ValueError(f"Unknown scenario: {name}")


async def run_all_scenarios(config: Optional[ServiceConfig] = None) -> List[Dict[str, Any]]:
    summaries: List[Dict[str, Any]] = []
    for name in SCENARIOS:
        res = await run_scenario(name, config=config)
        summaries.append(
            {
                "scenario": name,
                "direction": res.direction.value,
                "amd_result": res.amd_result.value if res.amd_result else None,
                "final_state": res.final_state.value,
                "compliance": res.compliance,
                "policy_blocked": res.diagnostics.get("policy_blocked", False),
                "rejection_reason": res.diagnostics.get("rejection_reason"),
                "latency_summary": res.diagnostics["latency_summary"],
                "stt_reconnects": res.diagnostics["stt_reconnects"],
                "smart_turn_holds": res.diagnostics["smart_turn_holds"],
                "smart_turn_resumes": res.diagnostics["smart_turn_resumes"],
                "barge_ins": res.diagnostics["barge_ins"],
                "tts_cache_hits": res.diagnostics["tts_cache_hits"],
                "transfer": (
                    {
                        "ok": res.transfer.ok,
                        "mode": res.transfer.mode.value,
                        "reason": res.transfer.payload.reason.value if res.transfer.payload else None,
                        "target": res.transfer.target_sip_uri,
                        "summary": res.transfer.payload.summary if res.transfer.payload else "",
                    }
                    if res.transfer
                    else None
                ),
            }
        )
    return summaries


def main() -> None:
    print(json.dumps(asyncio.run(run_all_scenarios()), indent=2))


if __name__ == "__main__":
    main()
