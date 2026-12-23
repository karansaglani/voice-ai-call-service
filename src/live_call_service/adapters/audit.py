"""Thread-safe PII-redacting audit log sinks implementing the AuditSink protocol."""

import json
import os
import threading
from typing import Iterable, Optional

from ..core.metrics import redact_pii, summarize_latencies
from ..domain.models import CallResult


class NoopAuditSink:
    def write(self, result: CallResult, extra_pii_terms: Optional[Iterable[str]] = None) -> None:
        return


class JsonlAuditSink:
    """Thread-safe append-only JSONL audit writer with 0600 permissions and PII redaction."""

    def __init__(self, path: str, redact: bool = True, target_p95_ms: float = 1200.0) -> None:
        self.path = path
        self.redact = redact
        self.target_p95_ms = target_p95_ms
        self._lock = threading.Lock()

    def write(self, result: CallResult, extra_pii_terms: Optional[Iterable[str]] = None) -> None:
        if not self.path:
            return
        transcript = [
            {
                "role": t["role"],
                "text": redact_pii(t["text"], extra_terms=extra_pii_terms) if self.redact else t["text"],
            }
            for t in result.transcript
        ]
        record = {
            "call_id": result.call_id,
            "direction": result.direction.value,
            "amd_result": result.amd_result.value if result.amd_result else None,
            "final_state": result.final_state.value,
            "compliance": result.compliance,
            "latency_summary": summarize_latencies(result.latencies, self.target_p95_ms),
            "transfer": (
                {
                    "ok": result.transfer.ok,
                    "mode": result.transfer.mode.value,
                    "target": result.transfer.target_sip_uri,
                    "reason": result.transfer.payload.reason.value if result.transfer.payload else None,
                    "used_fallback_queue": result.transfer.used_fallback_queue,
                }
                if result.transfer
                else None
            ),
            "diagnostics": result.diagnostics,
            "transcript": transcript,
        }
        line = (json.dumps(record) + "\n").encode("utf-8")
        with self._lock:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            # Owner-only permissions (0600) to avoid world-readable transcripts.
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
