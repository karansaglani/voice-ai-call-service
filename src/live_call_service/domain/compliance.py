"""Deterministic Receivables Management compliance state machine (FDCPA / Reg F).

Legal disclosures (recording notice, Mini-Miranda) and Right-Party Contact (RPC)
verification live strictly outside any LLM so they cannot be skipped, altered,
or leaked prior to identity verification.
"""

from dataclasses import dataclass
import hmac
import re
from typing import Dict, List, Optional

from .models import AccountContext, CallDirection, CallState, TransferMode, TransferReason

_FOUR_DIGIT_TOKEN_RE = re.compile(r"\b\d{4}\b")


@dataclass
class OrchestratorReply:
    text: str
    next_state: CallState
    is_verbatim_disclosure: bool = False
    transfer_reason: Optional[TransferReason] = None
    transfer_mode: TransferMode = TransferMode.WARM
    end_call: bool = False
    ttft_ms: float = 180.0


_AGENT_REQUEST_TERMS = ("human", "representative", "agent", "person", "supervisor", "operator")
_DISPUTE_TERMS = ("dispute", "not my debt", "don't owe", "dont owe", "wrong amount", "fraud", "already paid")
_CEASE_TERMS = ("stop calling", "cease and desist", "do not call", "lawyer", "attorney", "sue")
_PAY_TERMS = ("pay", "payment", "settle", "plan", "installment")
_BALANCE_TERMS = ("balance", "how much", "owe", "amount")
_BYE_TERMS = ("goodbye", "bye", "thank you", "thanks", "hang up", "all set")
_YES_TERMS = ("yes", "yeah", "speaking", "that's me", "thats me", "this is")
_NO_TERMS = ("wrong number", "not here", "don't know", "dont know", "no such person")


class ReceivablesOrchestrator:
    """Deterministic state machine wrapping every call before/around any LLM."""

    def __init__(
        self,
        account: AccountContext,
        company_name: str,
        max_fallback_turns: int = 2,
        direction: CallDirection = CallDirection.INBOUND,
    ) -> None:
        self.account = account
        self.company_name = company_name
        self.max_fallback_turns = max_fallback_turns
        self.direction = direction
        self.state = CallState.GREETING
        self.recording_notice_delivered = False
        self.verified_identity = False
        self.mini_miranda_delivered = False
        self.voicemail_left = False
        self.fallback_count = 0

    def verbatim_prompts(self) -> List[str]:
        """Exact prompts eligible for TTS pre-synthesis cache (~0 ms TTFB, exact wording)."""
        return [
            self._greeting_text(),
            self._verify_prompt_text(),
            self._mini_miranda_text(),
            self._wrong_party_text(),
            self._transfer_prompt_text(),
            self._voicemail_limited_content_text(),
        ]

    def _greeting_text(self) -> str:
        if self.direction == CallDirection.OUTBOUND:
            lead = f"Hello, this is the automated assistant calling from {self.company_name}."
        else:
            lead = f"Thank you for calling {self.company_name}."
        return (
            f"{lead} "
            "This call may be recorded for quality and compliance purposes. "
            f"Am I speaking with {self.account.debtor_full_name}?"
        )

    def _voicemail_limited_content_text(self) -> str:
        """Reg F Limited Content Message: safe callback request with zero debt/balance mention."""
        return (
            f"Hello, this is {self.company_name}. "
            "Please return our call at your earliest convenience. Thank you."
        )

    def _verify_prompt_text(self) -> str:
        return (
            "Thank you. To protect your privacy before I share any account details, "
            "could you please confirm the last four digits of your date of birth or ZIP code?"
        )

    def _mini_miranda_text(self) -> str:
        return (
            "Thank you for verifying. This is an attempt to collect a debt, and any information "
            f"obtained will be used for that purpose. Your account with {self.account.creditor_name} "
            f"has a current balance of ${self.account.balance_due_usd:.2f}. "
            "Would you like to discuss a payment option, ask a question, or speak with a specialist?"
        )

    def _wrong_party_text(self) -> str:
        return "I apologize for the inconvenience. I will note this and remove your number. Goodbye."

    def _transfer_prompt_text(self) -> str:
        return (
            "Of course. I am connecting you to a specialist now and passing along "
            "a brief summary so you won't have to repeat yourself."
        )

    def opening_prompt(self) -> OrchestratorReply:
        self.recording_notice_delivered = True
        self.state = CallState.GREETING
        return OrchestratorReply(
            text=self._greeting_text(),
            next_state=CallState.GREETING,
            is_verbatim_disclosure=True,
            ttft_ms=5.0,
        )

    def voicemail_prompt(self) -> OrchestratorReply:
        """Leave a Reg F Limited Content Message and end the call immediately."""
        self.voicemail_left = True
        self.state = CallState.ENDED
        return OrchestratorReply(
            text=self._voicemail_limited_content_text(),
            next_state=CallState.ENDED,
            is_verbatim_disclosure=True,
            end_call=True,
            ttft_ms=5.0,
        )

    def handle_utterance(self, user_text: str) -> OrchestratorReply:
        low = (user_text or "").strip().lower()

        if any(term in low for term in _CEASE_TERMS):
            self.state = CallState.TRANSFER_PENDING
            return OrchestratorReply(
                text=self._transfer_prompt_text(),
                next_state=CallState.TRANSFER_PENDING,
                is_verbatim_disclosure=True,
                transfer_reason=TransferReason.CEASE_AND_DESIST,
                transfer_mode=TransferMode.WARM,
                ttft_ms=8.0,
            )

        if any(term in low for term in _AGENT_REQUEST_TERMS):
            self.state = CallState.TRANSFER_PENDING
            return OrchestratorReply(
                text=self._transfer_prompt_text(),
                next_state=CallState.TRANSFER_PENDING,
                is_verbatim_disclosure=True,
                transfer_reason=TransferReason.CALLER_REQUESTED_AGENT,
                transfer_mode=TransferMode.WARM,
                ttft_ms=8.0,
            )

        if any(term in low for term in _DISPUTE_TERMS) and self.verified_identity:
            self.state = CallState.TRANSFER_PENDING
            return OrchestratorReply(
                text=self._transfer_prompt_text(),
                next_state=CallState.TRANSFER_PENDING,
                is_verbatim_disclosure=True,
                transfer_reason=TransferReason.DISPUTE,
                transfer_mode=TransferMode.WARM,
                ttft_ms=8.0,
            )

        if self.state == CallState.GREETING:
            if any(term in low for term in _NO_TERMS):
                self.state = CallState.ENDED
                return OrchestratorReply(
                    text=self._wrong_party_text(),
                    next_state=CallState.ENDED,
                    is_verbatim_disclosure=True,
                    end_call=True,
                    ttft_ms=5.0,
                )
            if any(term in low for term in _YES_TERMS) or self.account.debtor_first_name.lower() in low:
                self.state = CallState.VERIFY_IDENTITY
                self.fallback_count = 0
                return OrchestratorReply(
                    text=self._verify_prompt_text(),
                    next_state=CallState.VERIFY_IDENTITY,
                    is_verbatim_disclosure=True,
                    ttft_ms=5.0,
                )
            return self._fallback_or_transfer(
                f"Sorry, I didn't catch that. Am I speaking with {self.account.debtor_full_name}?"
            )

        if self.state == CallState.VERIFY_IDENTITY:
            # Exact 4-digit token match with constant-time compare (blocks substring brute-forcing).
            expected = self.account.dob_last4_or_zip.strip()
            candidates = _FOUR_DIGIT_TOKEN_RE.findall(low)
            matched = any(hmac.compare_digest(tok, expected) for tok in candidates)
            if matched:
                self.verified_identity = True
                self.mini_miranda_delivered = True
                self.state = CallState.ACTIVE
                self.fallback_count = 0
                return OrchestratorReply(
                    text=self._mini_miranda_text(),
                    next_state=CallState.ACTIVE,
                    is_verbatim_disclosure=True,
                    ttft_ms=5.0,
                )
            return self._fallback_or_transfer(
                "I couldn't verify those digits. Please say the last four digits of your date of birth or ZIP code."
            )

        if self.state == CallState.ACTIVE:
            if any(term in low for term in _DISPUTE_TERMS):
                self.state = CallState.TRANSFER_PENDING
                return OrchestratorReply(
                    text=self._transfer_prompt_text(),
                    next_state=CallState.TRANSFER_PENDING,
                    is_verbatim_disclosure=True,
                    transfer_reason=TransferReason.DISPUTE,
                    transfer_mode=TransferMode.WARM,
                    ttft_ms=8.0,
                )
            if any(term in low for term in _PAY_TERMS):
                self.fallback_count = 0
                half = self.account.balance_due_usd / 2.0
                return OrchestratorReply(
                    text=(
                        f"I can help with that. We can set up two equal payments of ${half:.2f} "
                        "or take the full balance today. Which works better for you, or would you prefer a specialist?"
                    ),
                    next_state=CallState.ACTIVE,
                    ttft_ms=210.0,
                )
            if any(term in low for term in _BALANCE_TERMS):
                self.fallback_count = 0
                return OrchestratorReply(
                    text=(
                        f"Your current balance with {self.account.creditor_name} is "
                        f"${self.account.balance_due_usd:.2f}. Would you like to set up a payment option?"
                    ),
                    next_state=CallState.ACTIVE,
                    ttft_ms=195.0,
                )
            if any(term in low for term in _BYE_TERMS):
                self.state = CallState.ENDED
                return OrchestratorReply(
                    text="Thank you for your time today. Have a great day. Goodbye.",
                    next_state=CallState.ENDED,
                    end_call=True,
                    ttft_ms=160.0,
                )
            return self._fallback_or_transfer(
                "I want to make sure I help accurately. Would you like your balance, a payment plan, or a human specialist?"
            )

        return OrchestratorReply(
            text="Thank you. Goodbye.",
            next_state=CallState.ENDED,
            end_call=True,
            ttft_ms=5.0,
        )

    def _fallback_or_transfer(self, reprompt: str) -> OrchestratorReply:
        self.fallback_count += 1
        if self.fallback_count >= self.max_fallback_turns:
            self.state = CallState.TRANSFER_PENDING
            return OrchestratorReply(
                text=self._transfer_prompt_text(),
                next_state=CallState.TRANSFER_PENDING,
                is_verbatim_disclosure=True,
                transfer_reason=TransferReason.REPEATED_FALLBACK,
                transfer_mode=TransferMode.WARM,
                ttft_ms=8.0,
            )
        return OrchestratorReply(text=reprompt, next_state=self.state, ttft_ms=120.0)

    def compliance_report(self) -> Dict[str, bool]:
        return {
            "recording_notice_delivered": self.recording_notice_delivered,
            "verified_identity": self.verified_identity,
            "mini_miranda_delivered": self.mini_miranda_delivered,
            "disclosure_never_before_rpc": (
                (not self.mini_miranda_delivered) or self.verified_identity
            ),
            "voicemail_left": self.voicemail_left,
        }
