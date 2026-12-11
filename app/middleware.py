"""Pure ASGI middleware: 1 MB body cap (413), X-Trace-Id header, low-cardinality metrics & JSON logs."""
import json
import time
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.telemetry import current_trace_id, get_otel_logger

MAX_BODY_BYTES = 1_048_576  # 1 MB ceiling
log = get_otel_logger("scoutly.http")


class _PayloadTooLargeError(Exception):
    pass


class ObservabilityAndBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, instruments: dict[str, Any]) -> None:
        self.app = app
        self.instruments = instruments

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        is_metrics_scrape = path == "/metrics"

        trace_id = current_trace_id()
        t0 = time.monotonic()
        status_code = 500

        if not is_metrics_scrape:
            self.instruments["in_flight"].add(1, {"method": method})

        # 1. Fast check on Content-Length header before reading any body bytes
        raw_headers = dict(scope.get("headers", []))
        content_length_raw = raw_headers.get(b"content-length")
        if content_length_raw is not None:
            try:
                if int(content_length_raw.decode("ascii")) > MAX_BODY_BYTES:
                    status_code = 413
                    await self._send_json(send, 413, {"detail": "Payload too large (max 1 MB)."}, trace_id)
                    self._record(scope, method, status_code, t0, trace_id, is_metrics_scrape)
                    return
            except ValueError:
                pass

        # 2. Streaming chunk-size guard (catches Transfer-Encoding: chunked uploads > 1 MB)
        received_bytes = 0

        async def limited_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"")
                received_bytes += len(body)
                if received_bytes > MAX_BODY_BYTES:
                    raise _PayloadTooLargeError()
            return message

        response_started = False

        async def send_with_trace_header(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"x-trace-id"
                ]
                headers.append((b"x-trace-id", trace_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, limited_receive, send_with_trace_header)
        except _PayloadTooLargeError:
            status_code = 413
            if not response_started:
                await self._send_json(send, 413, {"detail": "Payload too large (max 1 MB)."}, trace_id)
        except Exception:
            status_code = 500
            log.exception("Unhandled HTTP exception", extra={"fields": {"method": method, "path": path}})
            if not response_started:
                await self._send_json(send, 500, {"detail": "Internal server error."}, trace_id)
        finally:
            self._record(scope, method, status_code, t0, trace_id, is_metrics_scrape)

    def _record(
        self,
        scope: Scope,
        method: str,
        status_code: int,
        t0: float,
        trace_id: str,
        is_metrics_scrape: bool,
    ) -> None:
        if is_metrics_scrape:
            return
        elapsed = time.monotonic() - t0
        route_obj = scope.get("route")
        # Low-cardinality route template (e.g. "/candidates/{candidate_id}", NEVER raw IDs!)
        route_label = getattr(route_obj, "path", "__unmatched__")
        labels = {"route": route_label, "method": method, "status_code": str(status_code)}

        self.instruments["req_duration"].record(elapsed, labels)
        self.instruments["req_total"].add(1, labels)
        self.instruments["in_flight"].add(-1, {"method": method})

        log.info(
            "http_request",
            extra={
                "fields": {
                    "method": method,
                    "route": route_label,
                    "status_code": status_code,
                    "latency_ms": round(elapsed * 1000, 2),
                    "trace_id": trace_id,
                }
            },
        )

    @staticmethod
    async def _send_json(send: Send, status_code: int, payload: dict, trace_id: str) -> None:
        body = json.dumps(payload).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"x-trace-id", trace_id.encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
