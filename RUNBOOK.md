# On-Call Production Runbook — live-call-service

## 1. Quick Health Checks

- `GET /health` — check `active_calls`, `total_accepted`, `total_rejected`, `status`.
- `GET /ready` — returns `503` when `degraded_mode=true` or `active_calls >= max_concurrent_calls`; load balancer should stop sending new calls and SIP edge should failover via `302` to `FALLBACK_QUEUE_SIP_URI`.

## 2. Common Production Incidents

### A. Calls not reaching the AI agent
- Check `/ready` and `total_rejected` (`at_capacity` vs `degraded_mode`).
- Verify inbound SIP `INVITE` reaches edge and codec negotiates `PCMU/8000`.
- Confirm firewall/NAT allows RTP UDP media (watch for one-way audio).

### B. Caller talks, bot stays silent ("silent deafness")
- Check `stt_swallowed_errors`, `stt_reconnects`, and `stt_chunks_replayed` in diagnostics/logs.
- If `stt_reconnects` spikes: check upstream STT provider status/latency; keep `degraded_mode=true` to route callers straight to humans if reconnects fail repeatedly.

### C. Bot plays silence / dead air
- Check `tts_silent_audio_alerts` (peak PCM < `tts_silence_peak_threshold`).
- Confirm TTS output sample rate matches pipeline transport rate (`16000` Hz internally, `8000` Hz μ-law at PSTN).

### D. High voice-to-voice latency (`p95_v2v_ms > 1200`)
Isolate stage-by-stage before changing config:
1. `vad_wait_ms` high → endpointing/SmartTurn threshold too aggressive or noisy line keeping VAD open.
2. `stt_final_ms` high → STT provider region/jitter.
3. `orchestrator_ttft_ms` high → LLM prompt too large or provider throttling.
4. `tts_ttfb_ms` high → check `tts_cache_hits` (verbatim disclosures should hit cache ~2 ms) and sentence-level streaming.

### E. Failed handovers to human agents
- Check `transfer.used_fallback_queue` in audit JSONL.
- Primary warm-transfer webhook failing will automatically degrade to cold `SIP REFER` against `FALLBACK_QUEUE_SIP_URI`. Check CRM webhook availability and auth tokens.

### F. Outbound calls blocked (`403 Forbidden` on `POST /calls/outbound`)
- Inspect `reason` in the response or `outbound_blocked_policy` log event:
  - `dnc_listed` — caller is on Do-Not-Call / cease-and-desist list (do **not** override).
  - `missing_consent` — `has_prior_consent` must be literal boolean `true` (string `"true"` is rejected fail-closed).
  - `outside_calling_hours` — caller's `local_hour` is outside `[OUTBOUND_ALLOWED_START_HOUR, OUTBOUND_ALLOWED_END_HOUR)` (default `8 AM–9 PM`).
  - `attempt_limit_exceeded` — reached `OUTBOUND_MAX_ATTEMPTS_PER_7_DAYS` (default `7`).
- Blocked outbound calls do **not** consume an active call slot.

### G. Outbound voicemail handling (`amd_result: "voicemail"`)
- Confirm `compliance.voicemail_left` is `true` and `compliance.mini_miranda_delivered` is `false`. Only the safe Reg F Limited Content Message should appear in the transcript.

### H. Security & auth alerts (`401`, `429`, `insecure_bind_no_api_key`)
- **`401 Unauthorized`:** Missing or invalid `Authorization: Bearer` / `X-API-Key` header on mutating routes (`/health` and `/ready` stay public).
- **`429 Too Many Requests`:** Per-IP rate limit hit (`HTTP_RATE_LIMIT_PER_MIN`); response includes `Retry-After: 60`.
- **`insecure_bind_no_api_key` warning at startup:** Service bound outside loopback without `API_KEY`. Set `API_KEY` and `REQUIRE_AUTH=true` before exposing externally.
- **Audit log permissions:** Confirm `logs/calls_audit.jsonl` is `-rw-------` (`0600`). If an older file has looser permissions, run `chmod 600 logs/calls_audit.jsonl`.
