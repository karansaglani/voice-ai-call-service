"""End-to-end LiveCallPipeline with guaranteed resource cleanup and structured logging."""

from typing import Dict, List, Optional

from ..adapters.audio import TelephonyCodec
from ..adapters.audit import JsonlAuditSink, NoopAuditSink
from ..adapters.handover import HandoverManager
from ..adapters.stt import ReconnectingSTTService
from ..adapters.telephony import TelephonyGateway
from ..adapters.tts import TTSPreSynthCache, default_demo_synth
from ..adapters.vad_turn import EnergyVAD, HeuristicTurnAnalyzer, SmartTurnGate
from ..core.config import ServiceConfig
from ..core.logging import get_logger
from ..core.metrics import summarize_latencies
from ..domain.compliance import ReceivablesOrchestrator
from ..domain.models import (
    AccountContext,
    AMDResult,
    AudioChunk,
    CallDirection,
    CallEvent,
    CallResult,
    CallState,
    MediaPacket,
    TransferMode,
    TurnLatency,
)
from ..ports.interfaces import AuditSink, SynthFn

logger = get_logger(__name__)


class LiveCallPipeline:
    """Orchestrates one receivables voice call across all voice/telephony adapters."""

    def __init__(
        self,
        *,
        config: ServiceConfig,
        gateway: TelephonyGateway,
        handover: HandoverManager,
        synth_fn: Optional[SynthFn] = None,
        audit_sink: Optional[AuditSink] = None,
    ) -> None:
        self.config = config
        self.gateway = gateway
        self.handover = handover
        self._synth_fn = synth_fn or default_demo_synth
        self._audit_sink: AuditSink = audit_sink or (
            JsonlAuditSink(
                path=config.audit_log_path,
                redact=config.redact_pii_in_logs,
                target_p95_ms=config.v2v_target_p95_ms,
            )
            if config.audit_log_path
            else NoopAuditSink()
        )

    async def run_call(
        self,
        *,
        call_id: str,
        account: AccountContext,
        packets: List[MediaPacket],
        stt_drop_at_seq: Optional[int] = None,
        stt_drop_fail_connect_times: int = 0,
        transfer_mode: TransferMode = TransferMode.WARM,
        barge_in_at_seqs: Optional[List[int]] = None,
        direction: CallDirection = CallDirection.INBOUND,
        amd_result: Optional[AMDResult] = None,
    ) -> CallResult:
        codec = TelephonyCodec(self.config.pstn_sample_rate, self.config.internal_sample_rate)
        vad = EnergyVAD(
            energy_threshold=self.config.vad_energy_threshold,
            start_frames=self.config.vad_start_frames,
            stop_frames=self.config.vad_stop_frames,
            frame_duration_ms=self.config.frame_duration_ms,
        )
        turn_gate = SmartTurnGate(
            analyzer=HeuristicTurnAnalyzer(),
            max_hold_secs=self.config.smart_turn_max_hold_secs,
        )
        stt = ReconnectingSTTService(
            max_reconnect_attempts=self.config.stt_reconnect_attempts,
            base_delay_secs=self.config.stt_reconnect_base_delay_secs,
            max_buffer_chunks=self.config.stt_max_buffer_chunks,
        )
        orchestrator = ReceivablesOrchestrator(
            account=account,
            company_name=self.config.company_name,
            max_fallback_turns=self.config.max_fallback_turns,
            direction=direction,
        )
        tts = TTSPreSynthCache(
            synth_fn=self._synth_fn,
            cache_max=self.config.tts_cache_max,
            silence_peak_threshold=self.config.tts_silence_peak_threshold,
        )

        transcript: List[Dict[str, str]] = []
        latencies: List[TurnLatency] = []
        events: List[CallEvent] = []
        outbound_ulaw_frames = 0
        barge_in_count = 0
        bot_speaking_until_ms = 0.0
        barge_in_seqs = set(barge_in_at_seqs or [])
        transfer_result = None
        turn_index = 0
        last_barge_in_turn = False

        # Guaranteed slot release even if STT/TTS/orchestrator raises mid-call.
        try:
            for prompt in orchestrator.verbatim_prompts():
                await tts.prewarm(prompt)

            # Outbound voicemail: leave Reg F Limited Content Message with zero debt disclosure.
            if direction == CallDirection.OUTBOUND and amd_result == AMDResult.VOICEMAIL:
                vm = orchestrator.voicemail_prompt()
                synth = await tts.synthesize(vm.text)
                transcript.append({"role": "agent", "text": vm.text})
                outbound_ulaw_frames += len(
                    [codec.pcm16_internal_to_ulaw(f) for f in synth.audio_frames]
                )
                events.append(
                    CallEvent(
                        "voicemail_left",
                        0.0,
                        {"cache_hit": synth.cache_hit, "silent_audio": synth.silent_audio_detected},
                    )
                )
            else:
                opening = orchestrator.opening_prompt()
                synth = await tts.synthesize(opening.text)
                transcript.append({"role": "agent", "text": opening.text})
                outbound_ulaw_frames += len(
                    [codec.pcm16_internal_to_ulaw(f) for f in synth.audio_frames]
                )
                events.append(
                    CallEvent(
                        "agent_spoke",
                        0.0,
                        {
                            "state": opening.next_state.value,
                            "direction": direction.value,
                            "cache_hit": synth.cache_hit,
                            "silent_audio": synth.silent_audio_detected,
                        },
                    )
                )

            for pkt in packets:
                if orchestrator.state in (CallState.ENDED, CallState.TRANSFERRED):
                    break

                if stt_drop_at_seq is not None and pkt.sequence_number == stt_drop_at_seq:
                    stt.inject_drop(fail_connect_times=stt_drop_fail_connect_times)
                    events.append(
                        CallEvent("stt_socket_dropped", pkt.timestamp_ms, {"seq": pkt.sequence_number})
                    )
                    logger.warning(
                        "stt_socket_dropped",
                        extra={"call_id": call_id, "fields": {"seq": pkt.sequence_number}},
                    )

                pcm16 = codec.ulaw_to_pcm16_internal(pkt.payload_ulaw)
                chunk = AudioChunk(
                    pcm16=pcm16,
                    sample_rate=self.config.internal_sample_rate,
                    timestamp_ms=pkt.timestamp_ms,
                    meta_text=pkt.meta_text,
                    meta_incomplete=pkt.meta_incomplete,
                )

                await stt.send_audio(chunk)

                vad_events = vad.process(chunk)
                timeout_evt = turn_gate.check_timeout(pkt.timestamp_ms)
                if timeout_evt is not None:
                    events.append(
                        CallEvent(
                            "smart_turn_timeout", pkt.timestamp_ms, {"wait_ms": timeout_evt.wait_ms}
                        )
                    )
                    vad_events.append(timeout_evt)

                for raw_evt in vad_events:
                    if raw_evt.held_reason == "smart_turn_timeout":
                        forwarded = raw_evt
                    else:
                        forwarded = await turn_gate.handle_event(
                            raw_evt, last_meta_incomplete=vad.last_meta_incomplete
                        )

                    if forwarded is None:
                        events.append(
                            CallEvent("smart_turn_hold", pkt.timestamp_ms, {"reason": "incomplete_pause"})
                        )
                        continue

                    if forwarded.kind == "speech_start":
                        if self.config.barge_in_enabled and (
                            pkt.timestamp_ms < bot_speaking_until_ms
                            or pkt.sequence_number in barge_in_seqs
                        ):
                            bot_speaking_until_ms = pkt.timestamp_ms
                            barge_in_count += 1
                            last_barge_in_turn = True
                            events.append(
                                CallEvent("barge_in", pkt.timestamp_ms, {"seq": pkt.sequence_number})
                            )
                        continue

                    if forwarded.kind == "speech_stop":
                        stt_res = await stt.finalize_utterance()
                        if stt_res is None:
                            continue
                        turn_index += 1
                        transcript.append({"role": "caller", "text": stt_res.text})
                        if stt_res.replayed_after_reconnect:
                            events.append(
                                CallEvent(
                                    "stt_replayed_utterance",
                                    pkt.timestamp_ms,
                                    {"reconnects": stt.reconnect_count},
                                )
                            )

                        reply = orchestrator.handle_utterance(stt_res.text)
                        synth = await tts.synthesize(reply.text)
                        transcript.append({"role": "agent", "text": reply.text})
                        outbound_ulaw_frames += len(
                            [codec.pcm16_internal_to_ulaw(f) for f in synth.audio_frames]
                        )
                        if reply.end_call:
                            bot_speaking_until_ms = 0.0
                        else:
                            playout_ms = len(synth.audio_frames) * self.config.frame_duration_ms
                            bot_speaking_until_ms = pkt.timestamp_ms + playout_ms

                        latencies.append(
                            TurnLatency(
                                turn_index=turn_index,
                                vad_wait_ms=round(forwarded.wait_ms, 2),
                                stt_final_ms=stt_res.latency_ms,
                                orchestrator_ttft_ms=reply.ttft_ms,
                                tts_ttfb_ms=synth.ttfb_ms,
                                transport_ms=50.0,
                                tts_cache_hit=synth.cache_hit,
                                barge_in_interrupted=last_barge_in_turn,
                            )
                        )
                        last_barge_in_turn = False

                        events.append(
                            CallEvent(
                                "agent_spoke",
                                pkt.timestamp_ms,
                                {
                                    "state": reply.next_state.value,
                                    "cache_hit": synth.cache_hit,
                                    "silent_audio": synth.silent_audio_detected,
                                },
                            )
                        )

                        if reply.transfer_reason is not None:
                            transfer_result = self.handover.execute_transfer(
                                call_id=call_id,
                                account=account,
                                mode=transfer_mode,
                                reason=reply.transfer_reason,
                                verified_identity=orchestrator.verified_identity,
                                mini_miranda_delivered=orchestrator.mini_miranda_delivered,
                                transcript=transcript,
                                direction=direction,
                            )
                            orchestrator.state = CallState.TRANSFERRED
                            events.append(
                                CallEvent(
                                    "call_transferred",
                                    pkt.timestamp_ms,
                                    {
                                        "ok": transfer_result.ok,
                                        "mode": transfer_result.mode.value,
                                        "target": transfer_result.target_sip_uri,
                                        "reason": reply.transfer_reason.value,
                                        "used_fallback": transfer_result.used_fallback_queue,
                                    },
                                )
                            )
                            break
        finally:
            self.gateway.release_call(call_id)

        diagnostics = {
            "outbound_ulaw_frames": outbound_ulaw_frames,
            "barge_ins": barge_in_count,
            "smart_turn_holds": turn_gate.holds_started,
            "smart_turn_resumes": turn_gate.holds_discarded_on_resume,
            "smart_turn_timeouts": turn_gate.holds_released_on_timeout,
            "stt_reconnects": stt.reconnect_count,
            "stt_chunks_replayed": stt.chunks_replayed,
            "stt_swallowed_errors": stt.swallowed_errors,
            "tts_cache_hits": tts.hits,
            "tts_cache_misses": tts.misses,
            "tts_silent_audio_alerts": tts.silent_audio_alerts,
            "latency_summary": summarize_latencies(latencies, self.config.v2v_target_p95_ms),
        }
        result = CallResult(
            call_id=call_id,
            final_state=orchestrator.state,
            transcript=transcript,
            latencies=latencies,
            events=events,
            transfer=transfer_result,
            compliance=orchestrator.compliance_report(),
            diagnostics=diagnostics,
            direction=direction,
            amd_result=amd_result,
        )
        pii_terms = (account.debtor_full_name, account.debtor_first_name, account.account_ref)
        if isinstance(self._audit_sink, JsonlAuditSink):
            self._audit_sink.write(result, extra_pii_terms=pii_terms)
        else:
            self._audit_sink.write(result)
        logger.info(
            "call_completed",
            extra={
                "call_id": call_id,
                "fields": {
                    "direction": direction.value,
                    "final_state": result.final_state.value,
                    "p95_v2v_ms": diagnostics["latency_summary"]["p95_v2v_ms"],
                    "stt_reconnects": stt.reconnect_count,
                },
            },
        )
        return result
