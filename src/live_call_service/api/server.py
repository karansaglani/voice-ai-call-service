"""Hardened zero-dependency HTTP control plane for the Demo live-call-service.

Endpoints:
  GET  /health         - public liveness probe
  GET  /ready          - public readiness probe (503 if degraded or at capacity)
  POST /calls/inbound  - admit inbound call & return escaped SIP 200 OK / TwiML (or 302)
  POST /calls/outbound - check TCPA/DNC/hours/7-in-7, reserve slot & return SIP INVITE / payload
  POST /calls/release  - release an admitted call slot (idempotent)
  POST /simulate       - run a named scenario (or all) and return metrics/compliance JSON
  POST /agent-desk     - bounded, thread-safe mock CRM warm-transfer receiver
"""

import asyncio
import json
import threading
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Deque, Dict, Mapping, Optional, Tuple
from urllib.parse import urlparse

from ..adapters.telephony import TelephonyGateway
from ..application.simulator import SCENARIOS, run_all_scenarios, run_scenario
from ..core.config import ServiceConfig
from ..core.logging import configure_logging, get_logger
from ..core.security import (
    SlidingWindowRateLimiter,
    validate_call_id,
    validate_sip_user,
    validate_ws_url,
    verify_api_key,
)
from ..domain.models import OutboundPolicyContext

logger = get_logger(__name__)
_PUBLIC_ROUTES = {("GET", "/health"), ("GET", "/ready")}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class ServiceApp:
    """Thread-safe, testable HTTP router decoupled from socket binding."""

    def __init__(self, config: Optional[ServiceConfig] = None) -> None:
        self.config = config or ServiceConfig.from_env()
        self.gateway = TelephonyGateway(self.config)
        self._rate_limiter = SlidingWindowRateLimiter(
            max_requests=self.config.http_rate_limit_per_min, window_secs=60.0
        )
        self._desk_lock = threading.Lock()
        self.agent_desk_events: Deque[Dict[str, Any]] = deque(
            maxlen=self.config.agent_desk_history_max
        )

    def _is_authorized(self, headers: Mapping[str, str]) -> bool:
        if not self.config.api_key and not self.config.require_auth:
            return True
        lowered = {k.lower(): v for k, v in headers.items()}
        return verify_api_key(
            auth_header=lowered.get("authorization"),
            api_key_header=lowered.get("x-api-key"),
            expected_key=self.config.api_key,
        )

    def handle_request(
        self,
        method: str,
        raw_path: str,
        body: Dict[str, Any],
        headers: Optional[Mapping[str, str]] = None,
        client_ip: str = "127.0.0.1",
    ) -> Tuple[int, Dict[str, Any]]:
        path = urlparse(raw_path).path
        hdrs = headers or {}

        if not self._rate_limiter.allow(client_ip):
            return 429, {"error": "Rate limit exceeded"}

        if (method, path) not in _PUBLIC_ROUTES and not self._is_authorized(hdrs):
            return 401, {"error": "Unauthorized"}

        if method == "GET" and path == "/health":
            return 200, self.gateway.health_snapshot()

        if method == "GET" and path == "/ready":
            snap = self.gateway.health_snapshot()
            return (200 if snap["ready"] else 503), snap

        if method == "POST" and path == "/calls/inbound":
            try:
                call_id = validate_call_id(str(body.get("call_id", "")))
                from_num = validate_sip_user(str(body.get("from", "+15550001111")))
                ws_url = validate_ws_url(str(body.get("ws_url", "wss://localhost:8080/media")))
            except ValueError as exc:
                return 400, {"error": str(exc)}
            decision = self.gateway.admit_inbound_call(call_id, from_number=from_num, ws_url=ws_url)
            status = 200 if decision.accepted else 302
            return status, {
                "accepted": decision.accepted,
                "call_id": decision.call_id,
                "reason": decision.reason,
                "sip_response": decision.sip_response,
                "twiml": decision.twiml,
            }

        if method == "POST" and path == "/calls/outbound":
            try:
                call_id = validate_call_id(str(body.get("call_id", "")))
                to_num = validate_sip_user(str(body.get("to", "")))
                ws_url = validate_ws_url(str(body.get("ws_url", "wss://localhost:8080/media")))
                raw_policy = body.get("policy")
                if not isinstance(raw_policy, dict):
                    return 400, {"error": "policy object is required"}
                local_hour = int(raw_policy["local_hour"])
                attempts_7d = int(raw_policy.get("attempts_last_7_days", 0))
                policy = OutboundPolicyContext(
                    has_prior_consent=raw_policy.get("has_prior_consent") is True,
                    on_dnc_list=raw_policy.get("on_dnc_list", False) is not False,
                    caller_timezone=str(raw_policy.get("caller_timezone", "UTC")),
                    local_hour=local_hour,
                    attempts_last_7_days=attempts_7d,
                )
                decision = self.gateway.initiate_outbound_call(
                    call_id, to_number=to_num, policy=policy, ws_url=ws_url
                )
            except (KeyError, TypeError, ValueError) as exc:
                return 400, {"error": str(exc)}
            if decision.policy_blocked:
                return 403, {
                    "accepted": False,
                    "direction": decision.direction.value,
                    "call_id": decision.call_id,
                    "reason": decision.reason,
                }
            status = 202 if decision.accepted else (503 if decision.reason == "degraded_mode" else 302)
            return status, {
                "accepted": decision.accepted,
                "direction": decision.direction.value,
                "call_id": decision.call_id,
                "reason": decision.reason,
                "sip_invite": decision.sip_response,
                "carrier_payload": decision.carrier_payload,
            }

        if method == "POST" and path == "/calls/release":
            try:
                call_id = validate_call_id(str(body.get("call_id", "")))
            except ValueError as exc:
                return 400, {"error": str(exc)}
            self.gateway.release_call(call_id)
            return 200, {"released": True, "call_id": call_id}

        if method == "POST" and path == "/simulate":
            scenario = body.get("scenario")
            try:
                if not scenario or scenario == "all":
                    return 200, {"scenarios": asyncio.run(run_all_scenarios(self.config))}
                if scenario not in SCENARIOS:
                    return 400, {"error": f"Unknown scenario {scenario!r}", "valid": SCENARIOS}
                res = asyncio.run(run_scenario(scenario, self.config))
            except Exception:
                # Never leak raw exception internals / stack traces to clients.
                logger.exception("simulation_failed", extra={"fields": {"scenario": scenario}})
                return 500, {"error": "Internal server error"}
            return 200, {
                "call_id": res.call_id,
                "direction": res.direction.value,
                "amd_result": res.amd_result.value if res.amd_result else None,
                "final_state": res.final_state.value,
                "compliance": res.compliance,
                "diagnostics": res.diagnostics,
                "transcript": res.transcript,
                "transfer": (
                    {
                        "ok": res.transfer.ok,
                        "mode": res.transfer.mode.value,
                        "target": res.transfer.target_sip_uri,
                        "twiml": res.transfer.twiml,
                        "sip_message": res.transfer.sip_message,
                        "summary": res.transfer.payload.summary if res.transfer.payload else "",
                    }
                    if res.transfer
                    else None
                ),
            }

        if method == "POST" and path == "/agent-desk":
            with self._desk_lock:
                self.agent_desk_events.append(body)
                count = len(self.agent_desk_events)
            return 200, {"received": True, "count": count}

        return 404, {"error": f"Not found: {method} {path}"}


def run_server(host: Optional[str] = None, port: Optional[int] = None) -> None:
    cfg = ServiceConfig.from_env()
    configure_logging(cfg.log_level)
    app = ServiceApp(cfg)
    bind_host = host or cfg.http_host
    bind_port = port or cfg.http_port
    max_body = cfg.http_max_body_bytes

    if bind_host not in _LOOPBACK_HOSTS and not cfg.api_key:
        logger.warning(
            "insecure_bind_no_api_key",
            extra={"fields": {"host": bind_host, "advice": "Set API_KEY and REQUIRE_AUTH=true"}},
        )

    class Handler(BaseHTTPRequestHandler):
        timeout = cfg.http_socket_timeout_secs

        def _send(self, status: int, payload: Dict[str, Any]) -> None:
            request_id = uuid.uuid4().hex
            raw = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Request-ID", request_id)
            if status == 429:
                self.send_header("Retry-After", "60")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            status, payload = app.handle_request(
                "GET", self.path, {}, headers=self.headers, client_ip=self.client_address[0]
            )
            self._send(status, payload)

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send(400, {"error": "Invalid Content-Length header"})
                return
            if length < 0:
                self._send(400, {"error": "Negative Content-Length header"})
                return
            if length > max_body:
                self._send(413, {"error": f"Request body exceeds {max_body} bytes"})
                return
            raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
            try:
                body = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError as exc:
                self._send(400, {"error": f"Invalid JSON body: {exc.msg}"})
                return
            if not isinstance(body, dict):
                self._send(400, {"error": "JSON body must be an object"})
                return
            status, payload = app.handle_request(
                "POST", self.path, body, headers=self.headers, client_ip=self.client_address[0]
            )
            self._send(status, payload)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((bind_host, bind_port), Handler)
    logger.info("server_started", extra={"fields": {"host": bind_host, "port": bind_port}})
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    run_server()
