# Voice AI Live Call Service

A production-style, **zero-dependency Python 3.9+** prototype showing how to connect phone calls to a conversational AI agent safely and reliably in a regulated domain (receivables management).

> **Real vs. Simulated:** The telephony codec (`8 kHz G.711 μ-law ↔ 16 kHz PCM16`), SIP/TwiML generation, TCPA/Reg F pre-dial policy gate, deterministic compliance state machine, concurrency/TTL slot store, auth, rate limiting, XML/CRLF escaping, and PII-redacted `0600` audit logging are **real working implementations**. External carrier trunks, streaming STT/TTS APIs, and the ONNX turn model are **local stand-ins behind `Protocol` interfaces** so live providers swap in cleanly without changing core logic.

## What It Demonstrates

1. **Reliable inbound & outbound call handling** — SIP `200 OK` / `302` fallback admission control, outbound `TCPA/DNC/hours/7-in-7` pre-dial checks (`SIP INVITE` + Twilio AMD payload), idempotent call IDs, TTL-reaped concurrency slots, `try/finally` cleanup, and self-healing STT reconnect with audio replay.
2. **Natural, low-latency conversations** — debounced streaming VAD, `SmartTurnGate` (holds mid-sentence pauses, cancels on resume, releases on timeout), playout-window barge-in detection, sentence-level TTS splitting, cached verbatim compliance prompts (~2 ms TTFB), silent-audio checks, and per-stage V2V latency tracking (`p50`/`p95` vs `1200 ms` SLA).
3. **Compliance & smooth human handover** — deterministic FDCPA/Reg F state machine (direction-aware greetings, exact 4-digit RPC verification before Mini-Miranda, voicemail Limited Content Message), instant escalation on agent request / dispute / cease-and-desist, cold transfer (`SIP REFER` + TwiML), and warm transfer (CRM summary payload with retries and automatic cold fallback queue).

## Quickstart (Zero Installs, Zero API Keys)

```bash
# 1. Run all 28 automated tests (inbound, outbound, concurrency, security, audio)
python3 -m unittest discover -s tests -v

# 2. Run all 8 end-to-end call simulations (5 inbound + 3 outbound)
PYTHONPATH=src python3 -m live_call_service.application.simulator

# 3. Optional: write a PII-redacted audit log (0600 owner-only permissions)
AUDIT_LOG_PATH=logs/calls_audit.jsonl PYTHONPATH=src python3 -m live_call_service.application.simulator

# 4. Start the local HTTP control plane (no auth unless API_KEY is set)
PYTHONPATH=src python3 -m live_call_service.api.server
```

Want to inspect output without running anything? See [log_demo.json](log_demo.json) for sample PII-redacted call records across all 8 scenarios.

## Simulated Scenarios (8 Total)

| Scenario | Direction | What It Proves |
|---|---|---|
| `happy_path_payment` | Inbound | Full flow: recording notice → RPC → Mini-Miranda → payment plan → clean end (`barge_ins: 0`) |
| `mid_sentence_pause_smart_turn` | Inbound | 600 ms mid-sentence pause held and merged without cutting the caller off |
| `stt_drop_recovery` | Inbound | Mid-call STT socket drop auto-reconnects, replays buffered audio, then warm-transfers |
| `dispute_warm_transfer` | Inbound | Genuine interruption (`barge_ins: 1`) + post-RPC dispute warm handover with summary |
| `cease_and_desist_before_rpc` | Inbound | Pre-RPC legal trigger escalates immediately without disclosing debt details |
| `outbound_reminder_happy_path` | Outbound (`HUMAN`) | Policy-cleared outbound dial → RPC → Mini-Miranda → payment plan |
| `outbound_voicemail_limited_content` | Outbound (`VOICEMAIL`) | Leaves safe Reg F Limited Content Message with zero debt/balance mention |
| `outbound_blocked_tcpa_hours` | Outbound | Blocked at 10 PM local time *before* reserving a concurrency slot |

## Example HTTP Control-Plane Requests

```bash
curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8080/ready
curl -X POST http://127.0.0.1:8080/calls/inbound -H 'Content-Type: application/json' -d '{"call_id":"demo-1"}'
curl -X POST http://127.0.0.1:8080/calls/outbound -H 'Content-Type: application/json' -d '{"call_id":"out-1","to":"+15551234567","policy":{"has_prior_consent":true,"on_dnc_list":false,"caller_timezone":"America/Chicago","local_hour":14,"attempts_last_7_days":1}}'
curl -X POST http://127.0.0.1:8080/calls/release -H 'Content-Type: application/json' -d '{"call_id":"demo-1"}'
curl -X POST http://127.0.0.1:8080/simulate -H 'Content-Type: application/json' -d '{"scenario":"stt_drop_recovery"}'
```

## Architecture (Ports & Adapters)

```mermaid
flowchart LR
    Caller["Inbound / Outbound Call"] --> API["api/server.py"]
    API --> Policy["domain/outbound_policy.py"]
    Policy --> GW["adapters/telephony.py"]
    GW --> Pipe["application/pipeline.py"]
    Pipe --> Codec["audio.py -> vad_turn.py -> stt.py"]
    Codec --> Orch["domain/compliance.py"]
    Orch --> TTS["tts.py (Cache + Silent Guard)"]
    Orch --> Hand["handover.py (Cold / Warm)"]
    Pipe --> Audit["audit.py (0600 JSONL)"]
```

```text
src/live_call_service/
├── core/         # Frozen validated config, JSON logging, security primitives, metrics & PII redaction
├── domain/       # Pure models, TCPA/Reg F outbound gate & compliance state machine (zero I/O)
├── ports/        # PEP 544 Protocols (CallStateStore, TurnAnalyzer, SynthFn, AgentDeskSender, AuditSink)
├── adapters/     # Local/demo adapters (swappable one-by-one for live cloud/telephony services)
├── application/  # LiveCallPipeline (try/finally cleanup) & 8-scenario simulator
└── api/          # Thread-safe, hardened HTTP control plane (ThreadingHTTPServer)
```

Dependency direction is strictly one-way: `api -> application -> domain / ports`, `adapters -> ports / domain`, `core` shared.

See [ARCHITECTURE_AND_DESIGN.md](ARCHITECTURE_AND_DESIGN.md) for the full reliability, security, and privacy breakdown, and [RUNBOOK.md](RUNBOOK.md) for on-call incident triage.

## Production Swap-In Map

| Port / Adapter | Live Production Replacement |
|---|---|
| `CallStateStore` (`InMemoryCallStore`) | Redis / Valkey (atomic Lua `SET NX EX` for multi-pod scaling) |
| `TelephonyGateway` | SIP trunk (LiveKit SIP / Kamailio / Daily SIP) or Twilio Media Streams / Amazon Connect |
| `TelephonyCodec` (`audioop`) | Keep μ-law ↔ PCM16 logic; migrate to `audioop-lts` / `soxr` on Python 3.13+ |
| `TurnAnalyzer` / `EnergyVAD` | Silero VAD ONNX + SmartTurn v3 ONNX |
| `ReconnectingSTTService` | Deepgram / Sarvam WebSocket transport behind the same buffer/replay wrapper |
| `TTSPreSynthCache` / `SynthFn` | Sarvam / ElevenLabs streaming TTS behind the same cache + silent-audio guard |
| `ReceivablesOrchestrator` | Keep deterministic state machine outside the LLM; add LLM only inside `ACTIVE` turns |
| `HandoverManager` / `AgentDeskSender` | Live SIP `REFER` / Twilio Calls API + CRM/agent desktop webhook |
| `AuditSink` (`JsonlAuditSink`) | Async queue → KMS-encrypted object storage (S3) / OpenTelemetry |

## Tech Stack

- **Core Runtime (zero external deps):** Python 3.9+ stdlib (`audioop`, `asyncio`, `threading`, `collections`, `dataclasses`, `enum`, `typing.Protocol`, `http.server`, `urllib.parse`, `json`, `logging`, `re`, `hmac`, `hashlib`, `html`, `base64`, `os`, `stat`, `uuid`, `unittest`).
- **Packaging:** `pyproject.toml` (`setuptools` src-layout) with optional `[live]` (`pipecat-ai`, `twilio`, `fastapi`, `uvicorn`, `websockets`, `httpx`, `python-dotenv`) and `[dev]` (`pytest`, `ruff`, `mypy`) extras.
