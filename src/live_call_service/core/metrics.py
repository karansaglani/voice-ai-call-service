"""Per-stage voice-to-voice latency aggregation and PII redaction helpers."""

import math
import re
from typing import Any, Dict, Iterable, List, Optional

from ..domain.models import TurnLatency

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_AMOUNT_RE = re.compile(r"\$\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\$\d+(?:\.\d{2})?")
_DIGIT_SEQ_RE = re.compile(r"\b\d{4,}\b")
_PHONE_RE = re.compile(r"\+?\d[\d\-\s]{7,}\d")


def redact_pii(text: str, extra_terms: Optional[Iterable[str]] = None) -> str:
    """Mask emails, SSNs, phone numbers, dollar amounts, 4+ digit sequences, and optional names."""
    masked = text or ""
    masked = _EMAIL_RE.sub("[EMAIL_REDACTED]", masked)
    masked = _SSN_RE.sub("[SSN_REDACTED]", masked)
    masked = _PHONE_RE.sub("[PHONE_REDACTED]", masked)
    masked = _AMOUNT_RE.sub("[AMOUNT_REDACTED]", masked)
    masked = _DIGIT_SEQ_RE.sub("[DIGITS_REDACTED]", masked)
    if extra_terms:
        for term in extra_terms:
            cleaned = (term or "").strip()
            if len(cleaned) >= 2:
                masked = re.sub(rf"\b{re.escape(cleaned)}\b", "[NAME_REDACTED]", masked, flags=re.IGNORECASE)
    return masked


def percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[rank], 2)


def summarize_latencies(latencies: List[TurnLatency], target_p95_ms: float = 1200.0) -> Dict[str, Any]:
    totals = [t.total_v2v_ms for t in latencies]
    p50 = percentile(totals, 50)
    p95 = percentile(totals, 95)
    return {
        "turns": len(latencies),
        "p50_v2v_ms": p50,
        "p95_v2v_ms": p95,
        "max_v2v_ms": round(max(totals), 2) if totals else 0.0,
        "sla_target_p95_ms": target_p95_ms,
        "within_sla": p95 <= target_p95_ms if totals else True,
        "cache_hits": sum(1 for t in latencies if t.tts_cache_hit),
        "barge_ins": sum(1 for t in latencies if t.barge_in_interrupted),
    }
