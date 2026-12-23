# Live Call Service — Project Guide (Features, Reliability, Security & Privacy)

A complete reference document for the `Demo/live-call-service` project: what we built, how the architecture scales, how reliability/fault-tolerance works, what security controls protect the service, and how user privacy is safeguarded.

> **Core Design Rule:** Zero third-party dependencies are required for the core runtime (Python 3.9+ standard library only). All external systems (telephony, STT, TTS, turn model, Redis call store, CRM webhook, audit sink) sit behind explicit `Protocol` interfaces so live providers can be swapped in without touching domain or orchestration logic.

---

## 1. Goals Covered

| Core Deliverable | How This Service Solves It |
|---|---|
| **1. Calls reaching the AI agent reliably** | **Inbound** (`SIP 200 OK` / `302` fallback) and **Outbound** (`TCPA/DNC/hours/7-in-7` pre-dial gate → `SIP INVITE` + Twilio payload with AMD), real 8 kHz G.711 μ-law ↔ 16 kHz PCM16 codec, TTL-reaped concurrency slots, health/readiness probes, and self-healing STT reconnect with audio replay. |
| **2. Conversations that feel natural to callers** | Debounced streaming VAD, `SmartTurnGate` (holds mid-sentence pauses, cancels on resume, releases on max-hold timeout), playout-window barge-in detection, sentence-level TTS splitting, cached verbatim compliance prompts (~2 ms TTFB), silent-audio checks, and per-stage V2V latency tracking (`p50`/`p95` vs `1200 ms` SLA). |
| **3. Smooth handover to human agents** | Deterministic Receivables Management state machine (FDCPA/Reg F + direction-aware greetings + voicemail Limited Content Message), instant escalation on agent request / dispute / cease-and-desist / repeated fallback, cold transfer (`SIP REFER` + TwiML), and warm transfer (CRM summary JSON with retries and automatic cold fallback queue). |

---

## 2. Architecture (Ports & Adapters)

```mermaid
flowchart LR
    Inbound["Inbound Caller / PSTN"] --> API["api/server.py (HTTP Control Plane)"]
    Campaign["Outbound Dialer / API"] --> API
    API -- "POST /calls/inbound" --> GW["adapters/telephony.py (Admission & SIP INVITE / 200 OK)"]
    API -- "POST /calls/outbound" --> Policy["domain/outbound_policy.py (TCPA / DNC / Hours / 7-in-7)"]
    Policy -- "eligible" --> GW
    Policy -. "blocked (403, no slot used)" .-> Blocked["Rejected"]
    GW --> Store["adapters/call_store.py (CallStateStore)"]
    GW --> Pipe["application/pipeline.py (LiveCallPipeline)"]
    Pipe --> Codec["adapters/audio.py (8kHz u-law <-> 16kHz PCM16)"]
    Codec --> VAD["adapters/vad_turn.py (EnergyVAD + SmartTurnGate)"]
    VAD --> STT["adapters/stt.py (ReconnectingSTT)"]
    STT --> Orch["domain/compliance.py (ReceivablesOrchestrator)"]
    Orch --> TTS["adapters/tts.py (TTSPreSynthCache + Silent Guard)"]
    Orch --> Hand["adapters/handover.py (Cold/Warm Transfer)"]
    Pipe --> Audit["adapters/audit.py (JsonlAuditSink 0600)"]
```

> *Implementation note:* In code, `api/server.py` calls `TelephonyGateway.initiate_outbound_call()`, which runs `outbound_policy.py` internally on the outbound branch before acquiring a call slot. Inbound calls (`POST /calls/inbound`) never pass through `outbound_policy.py`.

### Package Layout & One-Way Dependency Rules
```text
src/live_call_service/
├── core/         # Frozen validated config, JSON structured logger, security primitives, latency metrics & PII redaction
├── domain/       # Pure models, outbound TCPA/Reg F policy gate (outbound_policy.py) & compliance state machine (zero I/O)
├── ports/        # PEP 544 Protocols (CallStateStore, TurnAnalyzer, SynthFn, AgentDeskSender, AuditSink)
├── adapters/     # Concrete local/demo implementations (swappable one-by-one for prod services)
├── application/  # Call orchestration pipeline & 8-scenario end-to-end simulator (5 inbound + 3 outbound)
└── api/          # Hardened, thread-safe HTTP control plane (inbound, outbound, release, simulate, probes)
```

- `api` → `application` → `domain` / `ports`
- `adapters` → `ports` / `domain`
- `core` → shared cross-cutting utilities

---

## 3. Complete Feature Inventory

### A. Telephony & Audio Layer
- **Inbound admission control** ([telephony.py](src/live_call_service/adapters/telephony.py)): enforces concurrency limits, returns `SIP/2.0 200 OK` + TwiML `<Connect><Stream>` when accepted, or fails over with `SIP/2.0 302 Moved Temporarily` + TwiML `<Dial><Sip>` to the fallback queue.
- **Outbound call initiation & pre-dial gate** ([outbound_policy.py](src/live_call_service/domain/outbound_policy.py), [telephony.py](src/live_call_service/adapters/telephony.py)): checks DNC list, prior express consent, allowed caller-local hours (`8 AM–9 PM`), and Reg F `7-in-7` attempt limits *before* reserving a slot or generating an escaped `SIP INVITE` + Twilio-compatible payload (`machine_detection: "Enable"`).
- **Twilio Media Streams framing**: `parse_twilio_media_event` and `encode_twilio_media_event` convert base64 JSON media packets to/from typed `MediaPacket` objects.
- **Real telephony audio codec** ([audio.py](src/live_call_service/adapters/audio.py)): stateful `audioop` G.711 μ-law ↔ 16-bit linear PCM conversion and 8 kHz ↔ 16 kHz resampling, plus RMS energy and peak amplitude measurement.
- **Synthetic 20 ms RTP-like generator**: builds realistic speech, silence, and low-level noise frames for repeatable local testing.

### B. Real-Time Conversation & Latency Layer
- **Debounced Energy VAD** ([vad_turn.py](src/live_call_service/adapters/vad_turn.py)): requires consecutive voiced frames (`vad_start_frames=3`, 60 ms) to start speech and silence frames (`vad_stop_frames=12`, 240 ms) to stop—preventing low-level noise from triggering false turns.
- **SmartTurnGate** ([vad_turn.py](src/live_call_service/adapters/vad_turn.py)): when a pause looks `INCOMPLETE`, holds the `speech_stop` event for up to `1.5 s`. If the caller resumes speaking, the held stop is discarded so the utterance stays whole; if timeout expires, the stop releases so the call never stalls.
- **Playout-window barge-in detection** ([pipeline.py](src/live_call_service/application/pipeline.py)): tracks `bot_speaking_until_ms` from synthesized audio duration; normal post-prompt replies count as `0` barge-ins, while speaking over active bot audio registers a real interruption.
- **TTS pre-synthesis cache** ([tts.py](src/live_call_service/adapters/tts.py)): LRU cache pre-warms fixed legal disclosures out-of-band so hits return ~2 ms TTFB (vs ~190 ms live synthesis) and guarantee verbatim wording. Dynamic replies are split by sentence for streaming delivery.
- **Silent-audio diagnostic guard** ([tts.py](src/live_call_service/adapters/tts.py)): inspects peak PCM amplitude on every synthesized response and increments `tts_silent_audio_alerts` if dead air occurs.
- **Per-stage latency reporting** ([metrics.py](src/live_call_service/core/metrics.py)): sums `vad_wait_ms + stt_final_ms + orchestrator_ttft_ms + tts_ttfb_ms + transport_ms` per turn and computes `p50`, `p95`, `max`, and SLA pass/fail (`<= 1200 ms`).

### C. Compliance & Human Handover Layer
- **Deterministic state machine** ([compliance.py](src/live_call_service/domain/compliance.py)): enforces strict call flow outside any LLM with **direction-aware greetings** (*"Thank you for calling..."* for inbound vs *"calling from..."* for outbound) and a cached **Reg F Limited Content Message** when outbound `AMDResult.VOICEMAIL` is detected (zero debt, creditor, or balance mention):
  1. `GREETING` (recording notice + Right-Party Contact question)
  2. `VERIFY_IDENTITY` (exact 4-digit DOB/ZIP verification)
  3. `ACTIVE` (delivers Mini-Miranda debt-collection disclosure + balance + payment-plan / balance / goodbye handling; `CallState.DISCLOSURE` is also reserved in the enum for future multi-step disclosures)
  4. `TRANSFER_PENDING` → `TRANSFERRED` (global interrupts: cease-and-desist, human agent request, dispute, wrong-party exit, or repeated fallback).
- **Cold & warm transfers** ([handover.py](src/live_call_service/adapters/handover.py)):
  - **Cold:** `SIP REFER` + TwiML `<Dial><Sip>` to human queue.
  - **Warm:** builds structured `TransferPayload` (verification status, Mini-Miranda flag, escalation reason, concise summary, last 6 transcript turns, custom `X-Demo-*` SIP headers) and posts to the agent desk with retries.

### D. Control Plane, Observability & Simulator
- **HTTP Control Plane** ([server.py](src/live_call_service/api/server.py)): `GET /health`, `GET /ready`, `POST /calls/inbound`, `POST /calls/outbound` (`202` accepted / `403` blocked by policy / `503` degraded / `302` at capacity), `POST /calls/release`, `POST /simulate`, `POST /agent-desk`.
- **Structured JSON Logging** ([logging.py](src/live_call_service/core/logging.py)): single-line JSON logs with timestamps, level, message, and `call_id` correlation.
- **8-Scenario End-to-End Simulator** ([simulator.py](src/live_call_service/application/simulator.py)):
  1. `happy_path_payment` (inbound) — full compliant payment-plan call
  2. `mid_sentence_pause_smart_turn` (inbound) — 600 ms mid-sentence pause held and resumed
  3. `stt_drop_recovery` (inbound) — injected STT socket drop with reconnect & audio replay
  4. `dispute_warm_transfer` (inbound) — genuine barge-in + post-RPC dispute warm handover
  5. `cease_and_desist_before_rpc` (inbound) — immediate pre-RPC escalation without leaking account info
  6. `outbound_reminder_happy_path` (outbound, `HUMAN`) — policy-cleared reminder → RPC → Mini-Miranda → payment plan
  7. `outbound_voicemail_limited_content` (outbound, `VOICEMAIL`) — leaves safe callback message with zero debt disclosure
  8. `outbound_blocked_tcpa_hours` (outbound) — blocked at 10 PM before reserving a call slot (`policy_blocked: true`)

### E. Tech Stack Summary
- **Core Runtime:** Python 3.9+ stdlib only (`audioop`, `asyncio`, `threading`, `collections`, `dataclasses`, `enum`, `typing.Protocol`, `http.server`, `urllib.parse`, `json`, `logging`, `re`, `hmac`, `hashlib`, `html`, `base64`, `os`, `stat`, `uuid`, `unittest`).
- **Packaging:** `pyproject.toml` (`setuptools` src-layout) with optional `[live]` (`pipecat-ai`, `twilio`, `fastapi`, `uvicorn`, `websockets`, `httpx`, `python-dotenv`) and `[dev]` (`pytest`, `ruff`, `mypy`) extras.
- **Python 3.13+ Note:** `audioop` is removed in Python 3.13+; swap `adapters/audio.py` internals with `audioop-lts`, `numpy`, or `soxr`.

---

## 4. Reliability & Fault-Tolerance Engineering

| Failure Mode | How It Is Handled | Where |
|---|---|---|
| **Service overloaded / at capacity** | Rejects excess calls with `SIP 302` / TwiML redirect straight to the human fallback queue (never leaves callers in dead air). | [telephony.py](src/live_call_service/adapters/telephony.py) |
| **Degraded mode / dependency outage** | Setting `degraded_mode=True` flips `/ready` to `503` (stops load balancer traffic), redirects inbound calls to fallback queue (`302`), and rejects outbound initiation (`503`). | [telephony.py](src/live_call_service/adapters/telephony.py), [server.py](src/live_call_service/api/server.py) |
| **Duplicate SIP/webhook retries** | `admit_inbound_call` and `release_call` are idempotent—retrying the same `call_id` refreshes TTL instead of double-counting capacity. | [call_store.py](src/live_call_service/adapters/call_store.py) |
| **Crashed / abandoned calls leaking slots** | Monotonic-clock TTL reaper expires stale slots automatically; `pipeline.py` also guarantees `release_call()` in a `try ... finally` block on any mid-call exception. | [call_store.py](src/live_call_service/adapters/call_store.py), [pipeline.py](src/live_call_service/application/pipeline.py) |
| **Concurrent race conditions** | `threading.Lock` guards `InMemoryCallStore`, `TelephonyGateway.degraded_mode`, `HandoverManager`, `JsonlAuditSink`, `SlidingWindowRateLimiter`, and HTTP `agent_desk_events`. | `adapters/`, `core/`, `api/` |
| **STT WebSocket drops mid-call** | Swallows error storms, buffers audio in a bounded `deque(maxlen=500)`, reconnects with bounded backoff (3 attempts), and replays buffered chunks in order before resuming. | [stt.py](src/live_call_service/adapters/stt.py) |
| **Turn-model crash or infinite pause** | `SmartTurnGate` fails open (`COMPLETE`) if `analyze_end_of_turn` raises, and enforces `max_hold_secs=1.5` so a caller never hangs silently. | [vad_turn.py](src/live_call_service/adapters/vad_turn.py) |
| **Dead-air / silent TTS bug** | Checks peak PCM amplitude on every response and raises `tts_silent_audio_alerts`. | [tts.py](src/live_call_service/adapters/tts.py) |
| **Warm-transfer CRM webhook failure** | Bounded retries (`transfer_webhook_retries=2`); if all attempts fail, automatically degrades to a cold `SIP REFER` against `fallback_queue_sip_uri` with `used_fallback_queue=True`. | [handover.py](src/live_call_service/adapters/handover.py) |
| **Unbounded memory growth** | Bounded `deque` on STT replay buffer, agent-desk event history (`200`), LRU TTS cache (`24`), and opportunistic stale-key pruning in the rate limiter (`>4096` keys). | `adapters/`, `core/security.py`, `api/` |
| **Bad startup configuration** | Frozen `ServiceConfig` validates all numeric ranges, sample rates, and `REQUIRE_AUTH` invariants immediately at startup (`ValueError` on invalid env vars). | [config.py](src/live_call_service/core/config.py) |
| **Horizontal scaling** | `CallStateStore` protocol lets you drop in Redis/Valkey across multiple pods with zero changes to `TelephonyGateway` or `LiveCallPipeline`. | [interfaces.py](src/live_call_service/ports/interfaces.py) |

---

## 5. Security Controls Implemented

| Control | Threat Mitigated | Implementation |
|---|---|---|
| **Strict input validation** | Injection, oversized fields, log forgery | `validate_call_id` (`^[A-Za-z0-9._:-]{1,128}$`), `validate_sip_user`, `validate_sip_uri`, `validate_ws_url` in [security.py](src/live_call_service/core/security.py) |
| **SIP CRLF header sanitization** | SIP header injection / call hijacking | `sanitize_sip_header_value` rejects ASCII control chars (`\r`, `\n`, `\x00`) and caps length in [telephony.py](src/live_call_service/adapters/telephony.py) & [handover.py](src/live_call_service/adapters/handover.py) |
| **XML escaping on TwiML** | XML injection / toll fraud | `escape_xml` (`html.escape(..., quote=True)`) on every dynamic value in TwiML `<Stream>` and `<Dial><Sip>` |
| **Encrypted media URL check** | Unencrypted eavesdropping / SSRF | `validate_ws_url` enforces `wss://` (permits `ws://` only on loopback hosts `localhost`/`127.0.0.1`/`::1`) |
| **Constant-time API-key auth** | Unauthorized control-plane access & timing attacks | `verify_api_key` uses `hmac.compare_digest` for `Authorization: Bearer` and `X-API-Key`; `/health` & `/ready` remain public for probes |
| **Fail-closed auth config** | Accidental open production deploy | `REQUIRE_AUTH=true` without `API_KEY` raises `ValueError`; non-loopback bind without `API_KEY` logs an explicit startup warning |
| **Twilio webhook HMAC helper** | Forged telephony webhooks | `verify_twilio_signature` implements real Twilio HMAC-SHA1 verification in constant time (ready to attach to live Twilio routes) |
| **Rate limiting & DoS caps** | Abuse, CPU exhaustion, slowloris | Per-IP `SlidingWindowRateLimiter` (`429` + `Retry-After: 60`), `10 s` socket timeout, `64 KiB` max JSON body (`413`), negative/invalid `Content-Length` checks (`400`) |
| **HTTP security headers** | MIME sniffing, framing, sensitive caching | `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Cache-Control: no-store`, `X-Request-ID` |
| **Error-detail suppression** | Stack trace / internal path leakage | Unhandled simulation errors log internally and return generic `500 {"error": "Internal server error"}` |
| **RPC verification hardening** | Substring bypass & brute-force guessing | Exact 4-digit token regex (`\b\d{4}\b`) + `hmac.compare_digest`; locks out after `max_fallback_turns=2` and escalates to a human |
| **Fail-closed outbound policy booleans** | String/truthy bypass of consent or DNC flags | `POST /calls/outbound` requires `has_prior_consent is True` and treats non-`False` `on_dnc_list` as listed (`403` before slot acquisition) |

---

## 6. Privacy & User Data Protection

1. **Right-Party Contact (RPC) gating before disclosure**
   - The deterministic state machine guarantees that **debt-collection purpose (Mini-Miranda), creditor name, and balance are NEVER disclosed** before verifying the caller's exact 4-digit DOB/ZIP.
   - Verified on every call by the compliance invariant `disclosure_never_before_rpc`.
   - On pre-RPC escalations (like `cease_and_desist_before_rpc`), `TransferPayload.caller_name` is explicitly set to `"UNVERIFIED"`.
2. **Immediate opt-out / legal escalation**
   - Phrases such as *"stop calling"*, *"cease and desist"*, *"lawyer"*, *"attorney"*, or *"dispute"* bypass normal conversation flow immediately and route to a human specialist.
3. **Automatic PII redaction in persisted audit logs** ([metrics.py](src/live_call_service/core/metrics.py), [audit.py](src/live_call_service/adapters/audit.py))
   - Redacts **emails** (`[EMAIL_REDACTED]`), **SSNs** (`[SSN_REDACTED]`), **phone numbers** (`[PHONE_REDACTED]`), **dollar amounts** (`[AMOUNT_REDACTED]`), **4+ digit sequences** (`[DIGITS_REDACTED]`), and **debtor full/first names + account ref** (`[NAME_REDACTED]`).
   - Stdout logs (`call_completed`) omit transcripts and account details entirely (logging only `call_id`, `direction`, `final_state`, `p95_v2v_ms`, and `stt_reconnects`).
4. **Restrictive audit file permissions**
   - New JSONL audit files are created via `os.open(..., 0o600)` so only the owning OS user can read/write them (`-rw-------`).
5. **Data minimization in handovers & responses**
   - Warm transfer payloads include only the **last 6 transcript turns** (not unbounded call history).
   - HTTP responses set `Cache-Control: no-store` so proxies/browsers do not cache sensitive payloads.
   - Audit persistence is **opt-in** via `AUDIT_LOG_PATH` (defaults to `NoopAuditSink`).

---

## 7. Honest Scope Boundaries (Local Prototype vs. Production)

To take this from a working local service to live regulated PSTN traffic, the following **infrastructure & vendor components** are still required:

- **Live telephony & speech providers:** SIP trunk (LiveKit SIP / Kamailio / Daily SIP) or Twilio/Amazon Connect credentials; real streaming STT (Deepgram/Sarvam) & TTS (Sarvam/ElevenLabs); ONNX Silero VAD & SmartTurn v3 models; LLM behind `ACTIVE` non-disclosure turns; real audio-based AMD model for outbound voicemail detection.
- **Campaign state & mid-call auto-escalation:** Persistent database/queue (e.g., Postgres + SQS) to track outbound `7-in-7` attempts and caller timezone across days; automatic emergency cold transfer if STT exhausts all reconnect attempts or if `run_call()` hits an unhandled mid-call exception (currently releases the slot cleanly and re-raises).
- **Transport & storage encryption:** TLS termination (`https://`, `wss://`), `SRTP`/`DTLS-SRTP` for live audio, KMS-encrypted object storage (e.g., S3) with formal retention/deletion policies (FDCPA/Reg F, TCPA, and HIPAA if processing PHI).
- **Identity, edge & secrets:** Secret Manager (AWS Secrets Manager / Vault) instead of `.env`, live enforcement of `verify_twilio_signature()`, SIP mTLS / IP allowlisting, WAF / API Gateway, and Redis/Valkey `CallStateStore`.
- **Operational hardening:** Containerization (non-root user, read-only FS), OpenTelemetry/Prometheus dashboards & alerting, and `chmod 600` enforcement if an audit log file already existed prior to creation.

---

## 8. Quick Verification Commands

```bash
cd live-call-service

# 1. Run all 28 unit, inbound/outbound, concurrency, and security tests
python3 -m unittest discover -s tests -v

# 2. Run all 8 end-to-end call simulations (5 inbound + 3 outbound) and write a PII-redacted 0600 audit log
AUDIT_LOG_PATH=logs/calls_audit.jsonl PYTHONPATH=src python3 -m live_call_service.application.simulator

# 3. Verify permissions and pretty-print audit records
ls -la logs/calls_audit.jsonl
python3 -m json.tool --json-lines logs/calls_audit.jsonl 2>/dev/null || python3 -c "import json; [print(json.dumps(json.loads(l), indent=2)) for l in open('logs/calls_audit.jsonl')]"
```
