"""Comprehensive unit, concurrency, and integration tests for Demo live-call-service."""

import asyncio
import base64
import hashlib
import hmac
import os
import stat
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from live_call_service.adapters.audio import (
    TelephonyCodec,
    make_ulaw_packets,
    pcm16_peak,
    synth_tone_pcm16,
)
from live_call_service.adapters.call_store import InMemoryCallStore
from live_call_service.adapters.handover import HandoverManager
from live_call_service.adapters.telephony import (
    TelephonyGateway,
    encode_twilio_media_event,
    parse_twilio_media_event,
)
from live_call_service.adapters.tts import TTSPreSynthCache, check_audio_not_silent
from live_call_service.api.server import ServiceApp
from live_call_service.application.pipeline import LiveCallPipeline
from live_call_service.application.simulator import run_scenario
from live_call_service.core.config import ServiceConfig
from live_call_service.core.metrics import redact_pii
from live_call_service.core.security import (
    SlidingWindowRateLimiter,
    validate_call_id,
    validate_ws_url,
    verify_twilio_signature,
)
from live_call_service.domain.compliance import ReceivablesOrchestrator
from live_call_service.domain.models import (
    AccountContext,
    AMDResult,
    CallDirection,
    CallState,
    OutboundPolicyContext,
    TransferMode,
    TransferReason,
)
from live_call_service.domain.outbound_policy import evaluate_outbound_eligibility


def _account() -> AccountContext:
    return AccountContext(
        account_ref="CRM-10001",
        debtor_first_name="Asha",
        debtor_full_name="Asha Verma",
        dob_last4_or_zip="9034",
        balance_due_usd=250.0,
    )


class TestConfigAndCallStore(unittest.TestCase):
    def test_config_validation_rejects_invalid_values(self):
        with self.assertRaises(ValueError):
            ServiceConfig(max_concurrent_calls=0)
        with self.assertRaises(ValueError):
            ServiceConfig(v2v_target_p95_ms=-1.0)
        with self.assertRaises(ValueError):
            ServiceConfig(http_max_body_bytes=64)

    def test_call_store_ttl_reaps_stale_calls(self):
        now = {"t": 100.0}
        store = InMemoryCallStore(clock=lambda: now["t"])
        ok, reason = store.try_acquire("stale-1", max_concurrent=1, ttl_secs=10.0)
        self.assertTrue(ok)
        self.assertEqual(reason, "admitted")

        # Still alive at t=105 -> second call rejected.
        now["t"] = 105.0
        ok2, reason2 = store.try_acquire("fresh-2", max_concurrent=1, ttl_secs=10.0)
        self.assertFalse(ok2)
        self.assertEqual(reason2, "at_capacity")

        # Expired at t=111 -> stale slot reaped, new call admitted automatically.
        now["t"] = 111.0
        ok3, reason3 = store.try_acquire("fresh-2", max_concurrent=1, ttl_secs=10.0)
        self.assertTrue(ok3)
        self.assertEqual(reason3, "admitted")
        self.assertEqual(store.active_count(), 1)

    def test_concurrent_admission_never_exceeds_capacity(self):
        cfg = ServiceConfig(max_concurrent_calls=5)
        gw = TelephonyGateway(cfg)
        results = []
        lock = threading.Lock()

        def attempt(idx: int):
            d = gw.admit_inbound_call(f"concurrent-{idx}")
            with lock:
                results.append(d.accepted)

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(25)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sum(results), 5)
        self.assertEqual(gw.active_count, 5)
        self.assertEqual(gw.total_accepted, 5)
        self.assertEqual(gw.total_rejected, 20)


class TestTelephonyAndAudio(unittest.TestCase):
    def test_ulaw_roundtrip_and_resampling(self):
        codec = TelephonyCodec(8000, 16000)
        tone16 = synth_tone_pcm16(duration_ms=40, sample_rate=16000, freq_hz=440.0, amplitude=8000)
        ulaw = codec.pcm16_internal_to_ulaw(tone16)
        self.assertEqual(len(ulaw), 320)
        decoded16 = codec.ulaw_to_pcm16_internal(ulaw)
        self.assertGreater(pcm16_peak(decoded16), 2000)

    def test_twilio_media_event_roundtrip(self):
        raw = encode_twilio_media_event("MZ123", b"\xff\x7f\x00\x80", seq=7, timestamp_ms=140)
        event, pkt, meta = parse_twilio_media_event(raw)
        self.assertEqual(event, "media")
        self.assertEqual(meta["stream_sid"], "MZ123")
        self.assertEqual(pkt.sequence_number, 7)
        self.assertEqual(pkt.timestamp_ms, 140.0)
        self.assertEqual(pkt.payload_ulaw, b"\xff\x7f\x00\x80")

    def test_call_admission_capacity_and_degraded_failover(self):
        cfg = ServiceConfig(max_concurrent_calls=1)
        gw = TelephonyGateway(cfg)
        d1 = gw.admit_inbound_call("c1")
        self.assertTrue(d1.accepted)
        self.assertIn("200 OK", d1.sip_response)
        self.assertIn("<Stream", d1.twiml)

        d1_dup = gw.admit_inbound_call("c1")
        self.assertTrue(d1_dup.accepted)
        self.assertEqual(d1_dup.reason, "idempotent_existing")

        d2 = gw.admit_inbound_call("c2")
        self.assertFalse(d2.accepted)
        self.assertEqual(d2.reason, "at_capacity")
        self.assertIn("302 Moved Temporarily", d2.sip_response)
        self.assertIn(cfg.fallback_queue_sip_uri, d2.twiml)

        gw.release_call("c1")
        gw.degraded_mode = True
        d3 = gw.admit_inbound_call("c3")
        self.assertFalse(d3.accepted)
        self.assertEqual(d3.reason, "degraded_mode")


class TestComplianceAndHandover(unittest.TestCase):
    def test_mini_miranda_never_before_rpc_verification(self):
        orch = ReceivablesOrchestrator(_account(), "Demo")
        opening = orch.opening_prompt()
        self.assertIn("recorded", opening.text.lower())
        self.assertNotIn("attempt to collect a debt", opening.text.lower())

        r1 = orch.handle_utterance("Yes, speaking")
        self.assertEqual(r1.next_state, CallState.VERIFY_IDENTITY)
        self.assertFalse(orch.mini_miranda_delivered)

        r2 = orch.handle_utterance("My digits are 9034")
        self.assertTrue(orch.verified_identity)
        self.assertTrue(orch.mini_miranda_delivered)
        self.assertIn("attempt to collect a debt", r2.text.lower())
        self.assertTrue(orch.compliance_report()["disclosure_never_before_rpc"])

    def test_repeated_fallback_triggers_warm_transfer(self):
        orch = ReceivablesOrchestrator(_account(), "Demo", max_fallback_turns=2)
        orch.opening_prompt()
        r1 = orch.handle_utterance("mumble static")
        self.assertIsNone(r1.transfer_reason)
        r2 = orch.handle_utterance("still unclear")
        self.assertEqual(r2.transfer_reason, TransferReason.REPEATED_FALLBACK)

    def test_warm_transfer_retries_then_falls_back_to_cold_queue(self):
        cfg = ServiceConfig(transfer_webhook_retries=2)
        attempts = {"n": 0}

        def flaky_desk(payload):
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise RuntimeError("timeout")
            return True

        hm = HandoverManager(cfg, agent_desk_sender=flaky_desk)
        res = hm.execute_transfer(
            call_id="c-warm",
            account=_account(),
            mode=TransferMode.WARM,
            reason=TransferReason.DISPUTE,
            verified_identity=True,
            mini_miranda_delivered=True,
            transcript=[{"role": "caller", "text": "I dispute this charge"}],
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.attempts, 2)
        self.assertFalse(res.used_fallback_queue)
        self.assertIn("CRM-10001", res.payload.summary)

        hm_down = HandoverManager(cfg, agent_desk_sender=lambda p: False)
        res_fb = hm_down.execute_transfer(
            call_id="c-fb",
            account=_account(),
            mode=TransferMode.WARM,
            reason=TransferReason.CALLER_REQUESTED_AGENT,
            verified_identity=False,
            mini_miranda_delivered=False,
            transcript=[],
        )
        self.assertFalse(res_fb.ok)
        self.assertTrue(res_fb.used_fallback_queue)
        self.assertEqual(res_fb.mode, TransferMode.COLD)
        self.assertEqual(res_fb.target_sip_uri, cfg.fallback_queue_sip_uri)


class TestEndToEndScenarios(unittest.TestCase):
    def test_pipeline_releases_slot_even_when_synth_raises(self):
        async def exploding_synth(text):
            raise RuntimeError("upstream TTS crashed")

        cfg = ServiceConfig(max_concurrent_calls=1)
        gw = TelephonyGateway(cfg)
        hm = HandoverManager(cfg)
        gw.admit_inbound_call("c-boom")
        self.assertEqual(gw.active_count, 1)

        pipeline = LiveCallPipeline(config=cfg, gateway=gw, handover=hm, synth_fn=exploding_synth)
        with self.assertRaises(RuntimeError):
            asyncio.run(pipeline.run_call(call_id="c-boom", account=_account(), packets=[]))
        self.assertEqual(gw.active_count, 0)

    def test_happy_path_and_presynth_hits(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = os.path.join(tmp, "audit.jsonl")
            cfg = ServiceConfig(audit_log_path=audit_path)
            res = asyncio.run(run_scenario("happy_path_payment", config=cfg))
            self.assertEqual(res.final_state, CallState.ENDED)
            self.assertTrue(res.compliance["recording_notice_delivered"])
            self.assertTrue(res.compliance["verified_identity"])
            self.assertTrue(res.compliance["mini_miranda_delivered"])
            self.assertTrue(res.compliance["disclosure_never_before_rpc"])
            self.assertGreaterEqual(res.diagnostics["tts_cache_hits"], 3)
            self.assertEqual(res.diagnostics["barge_ins"], 0)
            self.assertTrue(res.diagnostics["latency_summary"]["within_sla"])

            with open(audit_path, "r", encoding="utf-8") as fh:
                line = fh.readline()
            self.assertNotIn("4821", line)
            self.assertNotIn("Priya Sharma", line)
            self.assertNotIn("$420.00", line)
            self.assertIn("DIGITS_REDACTED", line)
            self.assertIn("NAME_REDACTED", line)
            self.assertIn("AMOUNT_REDACTED", line)
            mode = stat.S_IMODE(os.stat(audit_path).st_mode)
            self.assertEqual(mode, 0o600)

    def test_smart_turn_holds_and_resumes_mid_sentence(self):
        res = asyncio.run(run_scenario("mid_sentence_pause_smart_turn"))
        self.assertGreaterEqual(res.diagnostics["smart_turn_holds"], 1)
        self.assertGreaterEqual(res.diagnostics["smart_turn_resumes"], 1)
        self.assertTrue(res.compliance["verified_identity"])

    def test_stt_drop_self_heals_and_replays_audio(self):
        res = asyncio.run(run_scenario("stt_drop_recovery"))
        self.assertEqual(res.final_state, CallState.TRANSFERRED)
        self.assertGreaterEqual(res.diagnostics["stt_reconnects"], 1)
        self.assertGreater(res.diagnostics["stt_chunks_replayed"], 0)
        self.assertTrue(res.transfer.ok)
        self.assertEqual(res.transfer.payload.reason, TransferReason.CALLER_REQUESTED_AGENT)

    def test_dispute_and_cease_and_desist_handover(self):
        dispute = asyncio.run(run_scenario("dispute_warm_transfer"))
        self.assertEqual(dispute.final_state, CallState.TRANSFERRED)
        self.assertEqual(dispute.transfer.payload.reason, TransferReason.DISPUTE)
        self.assertTrue(dispute.transfer.payload.verified_identity)
        self.assertEqual(dispute.diagnostics["barge_ins"], 1)

        cease = asyncio.run(run_scenario("cease_and_desist_before_rpc"))
        self.assertEqual(cease.final_state, CallState.TRANSFERRED)
        self.assertEqual(cease.transfer.payload.reason, TransferReason.CEASE_AND_DESIST)
        self.assertFalse(cease.transfer.payload.verified_identity)
        self.assertEqual(cease.transfer.payload.caller_name, "UNVERIFIED")
        self.assertTrue(cease.compliance["disclosure_never_before_rpc"])

    def test_silent_tts_audio_diagnostic_alert(self):
        async def silent_synth(text):
            return [b"\x00\x00" * 320]

        cfg = ServiceConfig()
        gw = TelephonyGateway(cfg)
        hm = HandoverManager(cfg)
        pipeline = LiveCallPipeline(config=cfg, gateway=gw, handover=hm, synth_fn=silent_synth)
        packets = make_ulaw_packets([("speech", 240, "Yes speaking", False), ("silence", 360, None, False)])
        res = asyncio.run(pipeline.run_call(call_id="c-silent", account=_account(), packets=packets))
        self.assertGreaterEqual(res.diagnostics["tts_silent_audio_alerts"], 1)
        audible, _ = check_audio_not_silent([b"\x00\x00" * 320])
        self.assertFalse(audible)

    def test_presynth_cache_hit_and_miss(self):
        async def fake_synth(text):
            return [synth_tone_pcm16(100, amplitude=5000)]

        cache = TTSPreSynthCache(fake_synth, cache_max=2)
        asyncio.run(cache.prewarm("Hello world."))
        hit = asyncio.run(cache.synthesize("Hello   world."))
        self.assertTrue(hit.cache_hit)
        self.assertLess(hit.ttfb_ms, 10.0)
        miss = asyncio.run(cache.synthesize("Uncached response. Second sentence."))
        self.assertFalse(miss.cache_hit)
        self.assertEqual(len(miss.audio_frames), 2)

    def test_http_app_endpoints_and_query_string_and_release(self):
        app = ServiceApp(ServiceConfig(max_concurrent_calls=2, agent_desk_history_max=2))
        s, h = app.handle_request("GET", "/health?probe=k8s", {})
        self.assertEqual(s, 200)
        self.assertTrue(h["ready"])

        s, bad = app.handle_request("POST", "/calls/inbound", {})
        self.assertEqual(s, 400)

        s, inbound = app.handle_request("POST", "/calls/inbound", {"call_id": "http-1"})
        self.assertEqual(s, 200)
        self.assertTrue(inbound["accepted"])
        self.assertEqual(app.gateway.active_count, 1)

        s, rel = app.handle_request("POST", "/calls/release", {"call_id": "http-1"})
        self.assertEqual(s, 200)
        self.assertEqual(app.gateway.active_count, 0)

        s, sim = app.handle_request("POST", "/simulate", {"scenario": "all"})
        self.assertEqual(s, 200)
        self.assertEqual(len(sim["scenarios"]), 8)

        for i in range(4):
            app.handle_request("POST", "/agent-desk", {"seq": i})
        self.assertEqual(len(app.agent_desk_events), 2)

    def test_redact_pii(self):
        self.assertEqual(
            redact_pii(
                "Email a@b.com, SSN 123-45-6789, phone +1 555-234-5678, owe $420.00, zip 4821, Priya Sharma",
                extra_terms=("Priya Sharma", "Priya"),
            ),
            "Email [EMAIL_REDACTED], SSN [SSN_REDACTED], phone [PHONE_REDACTED], owe [AMOUNT_REDACTED], zip [DIGITS_REDACTED], [NAME_REDACTED]",
        )


class TestSecurityControls(unittest.TestCase):
    def test_sip_crlf_and_xml_injection_blocked(self):
        cfg = ServiceConfig()
        gw = TelephonyGateway(cfg)
        with self.assertRaises(ValueError):
            gw.admit_inbound_call("c1\r\nRefer-To: <sip:evil@attacker.test>")
        with self.assertRaises(ValueError):
            gw.admit_inbound_call('"/><Dial><Sip>sip:evil@x</Sip></Dial><x a="')
        with self.assertRaises(ValueError):
            validate_ws_url("ws://remote-attacker.example.com/media")
        self.assertEqual(validate_ws_url("ws://127.0.0.1:8080/media"), "ws://127.0.0.1:8080/media")
        self.assertEqual(validate_ws_url("wss://media.demo.local/stream"), "wss://media.demo.local/stream")
        self.assertEqual(validate_call_id("call-abc_123:45"), "call-abc_123:45")

    def test_rpc_blocks_substring_trick_and_locks_out_brute_force(self):
        orch = ReceivablesOrchestrator(_account(), "Demo", max_fallback_turns=2)
        orch.opening_prompt()
        orch.handle_utterance("Yes speaking")
        # Substring containing 9034 inside a longer digit sequence must NOT verify.
        r1 = orch.handle_utterance("Try 0009034000")
        self.assertFalse(orch.verified_identity)
        self.assertIsNone(r1.transfer_reason)
        # Second failed attempt triggers human escalation instead of unlimited guessing.
        r2 = orch.handle_utterance("1111")
        self.assertFalse(orch.verified_identity)
        self.assertEqual(r2.transfer_reason, TransferReason.REPEATED_FALLBACK)

    def test_api_key_auth_and_rate_limit(self):
        cfg = ServiceConfig(api_key="top-secret-key", require_auth=True, http_rate_limit_per_min=3)
        app = ServiceApp(cfg)
        # Health stays public for probes.
        s, _ = app.handle_request("GET", "/health", {})
        self.assertEqual(s, 200)
        # Mutating route without key -> 401.
        s, _ = app.handle_request("POST", "/calls/inbound", {"call_id": "sec-1"})
        self.assertEqual(s, 401)
        # Mutating route with valid Bearer token -> 200.
        s, _ = app.handle_request(
            "POST",
            "/calls/inbound",
            {"call_id": "sec-1"},
            headers={"Authorization": "Bearer top-secret-key"},
        )
        self.assertEqual(s, 200)
        # 4th request from same IP within window -> 429.
        s, _ = app.handle_request("GET", "/health", {})
        self.assertEqual(s, 429)

    def test_require_auth_without_api_key_fails_closed(self):
        with self.assertRaises(ValueError):
            ServiceConfig(require_auth=True, api_key="")

    def test_twilio_hmac_signature_verification(self):
        url = "https://voice.demo.local/calls/inbound"
        params = {"CallSid": "CA123", "From": "+15551112222"}
        token = "twilio-auth-token"
        data = url + "".join(f"{k}{params[k]}" for k in sorted(params))
        sig = base64.b64encode(hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()
        self.assertTrue(verify_twilio_signature(url, params, sig, token))
        self.assertFalse(verify_twilio_signature(url, params, "bad-sig", token))
        self.assertFalse(verify_twilio_signature(url, params, sig, "wrong-token"))

    def test_rate_limiter_isolated_per_key(self):
        rl = SlidingWindowRateLimiter(max_requests=1, window_secs=60.0)
        self.assertTrue(rl.allow("ip-1"))
        self.assertFalse(rl.allow("ip-1"))
        self.assertTrue(rl.allow("ip-2"))


class TestInboundAndOutbound(unittest.TestCase):
    def test_direction_specific_greetings(self):
        inbound = ReceivablesOrchestrator(_account(), "Demo", direction=CallDirection.INBOUND)
        self.assertIn("thank you for calling", inbound.opening_prompt().text.lower())

        outbound = ReceivablesOrchestrator(_account(), "Demo", direction=CallDirection.OUTBOUND)
        self.assertIn("calling from demo", outbound.opening_prompt().text.lower())

    def test_outbound_policy_rules(self):
        cfg = ServiceConfig()
        ok = evaluate_outbound_eligibility(
            OutboundPolicyContext(True, False, "America/Chicago", 14, 2), cfg
        )
        self.assertTrue(ok.allowed)

        dnc = evaluate_outbound_eligibility(
            OutboundPolicyContext(True, True, "America/Chicago", 14, 0), cfg
        )
        self.assertFalse(dnc.allowed)
        self.assertEqual(dnc.reason, "dnc_listed")

        no_consent = evaluate_outbound_eligibility(
            OutboundPolicyContext(False, False, "America/Chicago", 14, 0), cfg
        )
        self.assertFalse(no_consent.allowed)
        self.assertEqual(no_consent.reason, "missing_consent")

        too_early = evaluate_outbound_eligibility(
            OutboundPolicyContext(True, False, "America/Chicago", 7, 0), cfg
        )
        self.assertFalse(too_early.allowed)
        self.assertEqual(too_early.reason, "outside_calling_hours")

        too_late = evaluate_outbound_eligibility(
            OutboundPolicyContext(True, False, "America/Chicago", 21, 0), cfg
        )
        self.assertFalse(too_late.allowed)
        self.assertEqual(too_late.reason, "outside_calling_hours")

        cap = evaluate_outbound_eligibility(
            OutboundPolicyContext(True, False, "America/Chicago", 14, 7), cfg
        )
        self.assertFalse(cap.allowed)
        self.assertEqual(cap.reason, "attempt_limit_exceeded")

    def test_outbound_scenarios_voicemail_and_blocked_hours(self):
        happy = asyncio.run(run_scenario("outbound_reminder_happy_path"))
        self.assertEqual(happy.direction, CallDirection.OUTBOUND)
        self.assertEqual(happy.amd_result, AMDResult.HUMAN)
        self.assertEqual(happy.final_state, CallState.ENDED)
        self.assertIn("calling from", happy.transcript[0]["text"].lower())
        self.assertTrue(happy.compliance["mini_miranda_delivered"])

        vm = asyncio.run(run_scenario("outbound_voicemail_limited_content"))
        self.assertEqual(vm.direction, CallDirection.OUTBOUND)
        self.assertEqual(vm.amd_result, AMDResult.VOICEMAIL)
        self.assertEqual(vm.final_state, CallState.ENDED)
        self.assertTrue(vm.compliance["voicemail_left"])
        self.assertFalse(vm.compliance["mini_miranda_delivered"])
        joined = " ".join(t["text"].lower() for t in vm.transcript)
        self.assertNotIn("debt", joined)
        self.assertNotIn("balance", joined)
        self.assertNotIn("$", joined)

        blocked = asyncio.run(run_scenario("outbound_blocked_tcpa_hours"))
        self.assertEqual(blocked.direction, CallDirection.OUTBOUND)
        self.assertTrue(blocked.diagnostics["policy_blocked"])
        self.assertEqual(blocked.diagnostics["rejection_reason"], "outside_calling_hours")
        self.assertEqual(blocked.transcript, [])

    def test_http_outbound_endpoint_auth_policy_and_fail_closed_booleans(self):
        app = ServiceApp(ServiceConfig(api_key="k", require_auth=True))
        hdr = {"Authorization": "Bearer k"}

        s, _ = app.handle_request("POST", "/calls/outbound", {"call_id": "o1", "to": "+15551112222"})
        self.assertEqual(s, 401)

        # String "true" must NOT count as consent (fail-closed boolean check).
        s, blocked = app.handle_request(
            "POST",
            "/calls/outbound",
            {
                "call_id": "o1",
                "to": "+15551112222",
                "policy": {"has_prior_consent": "true", "on_dnc_list": False, "local_hour": 14},
            },
            headers=hdr,
        )
        self.assertEqual(s, 403)
        self.assertEqual(blocked["reason"], "missing_consent")
        self.assertEqual(app.gateway.active_count, 0)

        s, accepted = app.handle_request(
            "POST",
            "/calls/outbound",
            {
                "call_id": "o2",
                "to": "+15551112222",
                "policy": {
                    "has_prior_consent": True,
                    "on_dnc_list": False,
                    "caller_timezone": "America/New_York",
                    "local_hour": 11,
                    "attempts_last_7_days": 1,
                },
            },
            headers=hdr,
        )
        self.assertEqual(s, 202)
        self.assertEqual(accepted["direction"], "outbound")
        self.assertIn("INVITE sip:+15551112222@", accepted["sip_invite"])
        self.assertEqual(accepted["carrier_payload"]["machine_detection"], "Enable")
        self.assertEqual(app.gateway.active_count, 1)


if __name__ == "__main__":
    unittest.main()
