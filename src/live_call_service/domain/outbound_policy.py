"""Pure outbound pre-dial compliance gate (TCPA / DNC / Reg F calling hours & 7-in-7)."""

from dataclasses import dataclass

from ..core.config import ServiceConfig
from .models import OutboundPolicyContext


@dataclass(frozen=True)
class OutboundDecision:
    allowed: bool
    reason: str


def evaluate_outbound_eligibility(
    policy: OutboundPolicyContext, config: ServiceConfig
) -> OutboundDecision:
    """Validate whether an automated outbound reminder call may be placed.

    Checks run in strict safety order before reserving a concurrency slot or
    sending a SIP INVITE / carrier dial request.
    """
    if policy.on_dnc_list:
        return OutboundDecision(allowed=False, reason="dnc_listed")
    if not policy.has_prior_consent:
        return OutboundDecision(allowed=False, reason="missing_consent")
    if not (0 <= policy.local_hour <= 23):
        raise ValueError(f"local_hour must be between 0 and 23, got {policy.local_hour}")
    if policy.attempts_last_7_days < 0:
        raise ValueError(
            f"attempts_last_7_days must be >= 0, got {policy.attempts_last_7_days}"
        )
    if not (config.outbound_allowed_start_hour <= policy.local_hour < config.outbound_allowed_end_hour):
        return OutboundDecision(allowed=False, reason="outside_calling_hours")
    if policy.attempts_last_7_days >= config.outbound_max_attempts_per_7_days:
        return OutboundDecision(allowed=False, reason="attempt_limit_exceeded")
    return OutboundDecision(allowed=True, reason="eligible")
