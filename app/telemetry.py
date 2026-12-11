"""Reusable OpenTelemetry setup for Scoutly: Traces (Jaeger), Metrics (Prometheus), JSON Logs."""
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Response
from opentelemetry import metrics, propagate, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.engine import Engine

# Scrubs Gemini, Tavily, GitHub, Bearer tokens, raw JWTs, and Postgres URL credentials
SECRET_RE = re.compile(
    r"(AIza[0-9A-Za-z_\-]{10,}"
    r"|tvly-[A-Za-z0-9_\-]{8,}"
    r"|ghp_[A-Za-z0-9_]+"
    r"|github_pat_[A-Za-z0-9_]+"
    r"|Bearer\s+[A-Za-z0-9._\-]+"
    r"|eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"
    r"|postgresql(?:\+[a-z0-9_]+)?://[^:\s]+:[^@\s]+@)"
)

# Second-based buckets covering fast 5ms DB/CRUD reads AND multi-second AI agent runs
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 30.0)

_TRACER_PROVIDER: TracerProvider | None = None
_METER_PROVIDER: MeterProvider | None = None
_INSTRUMENTS: dict[str, Any] = {}
_SQLA_INSTRUMENTED = False


def redact_secrets(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


class OTelJsonFormatter(logging.Formatter):
    """Formats every log as 1 JSON line stamped with trace_id, span_id, and secret scrubbing."""

    def __init__(self, service_name: str = "scoutly-api") -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        span = trace.get_current_span()
        ctx = span.get_span_context() if span else None
        valid = bool(ctx and ctx.is_valid)

        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service_name,
            "trace_id": format(ctx.trace_id, "032x") if valid else None,
            "span_id": format(ctx.span_id, "016x") if valid else None,
            "msg": redact_secrets(record.getMessage()),
        }
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            for key, value in extra_fields.items():
                payload[key] = redact_secrets(value) if isinstance(value, str) else value
        if record.exc_info:
            payload["exception"] = redact_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def get_otel_logger(name: str = "scoutly", service_name: str = "scoutly-api") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(OTelJsonFormatter(service_name=service_name))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def setup_telemetry(
    app: FastAPI,
    engine: Engine | None = None,
    service_name: str = "scoutly-api",
) -> tuple[trace.Tracer, dict[str, Any]]:
    """Configures OTel Traces + Prometheus /metrics + FastAPI/SQLAlchemy auto-instrumentation."""
    global _TRACER_PROVIDER, _METER_PROVIDER, _INSTRUMENTS, _SQLA_INSTRUMENTED

    env_name = os.getenv("DEPLOYMENT_ENV", "local-dev")
    resource = Resource.create({SERVICE_NAME: service_name, "deployment.environment": env_name})

    if _TRACER_PROVIDER is None:
        _TRACER_PROVIDER = TracerProvider(resource=resource)
        otlp_url = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        if otlp_url:
            _TRACER_PROVIDER.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_url))
            )
        trace.set_tracer_provider(_TRACER_PROVIDER)

    if _METER_PROVIDER is None:
        _METER_PROVIDER = MeterProvider(
            resource=resource,
            metric_readers=[PrometheusMetricReader()],
            views=[
                View(
                    instrument_name="scoutly_request_duration_seconds",
                    aggregation=ExplicitBucketHistogramAggregation(boundaries=LATENCY_BUCKETS),
                ),
                View(
                    instrument_name="scoutly_agent_duration_seconds",
                    aggregation=ExplicitBucketHistogramAggregation(boundaries=LATENCY_BUCKETS),
                ),
            ],
        )
        metrics.set_meter_provider(_METER_PROVIDER)
        meter = metrics.get_meter(service_name)
        _INSTRUMENTS = {
            "req_duration": meter.create_histogram("scoutly_request_duration_seconds", unit="s"),
            "agent_duration": meter.create_histogram("scoutly_agent_duration_seconds", unit="s"),
            "req_total": meter.create_counter("scoutly_requests_total"),
            "in_flight": meter.create_up_down_counter("scoutly_in_flight_requests"),
            # Anthropic Phase 5 (Sustain) Drift Counters — strictly low-cardinality labels only!
            "agent_runs": meter.create_counter("scoutly_agent_runs_total"),
            "grounded_dropped": meter.create_counter("scoutly_agent_grounded_dropped_total"),
        }

    if not getattr(app.state, "otel_instrumented", False):
        FastAPIInstrumentor.instrument_app(app)

        @app.get("/metrics", include_in_schema=False)
        def prometheus_metrics():
            return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

        app.state.otel_instrumented = True

    if engine is not None and not _SQLA_INSTRUMENTED:
        SQLAlchemyInstrumentor().instrument(engine=engine)
        _SQLA_INSTRUMENTED = True

    return trace.get_tracer(service_name), _INSTRUMENTS


def attach_test_span_exporter(exporter: SpanExporter) -> None:
    """Attaches an InMemorySpanExporter during pytest so tests can assert real spans."""
    if _TRACER_PROVIDER is not None:
        _TRACER_PROVIDER.add_span_processor(SimpleSpanProcessor(exporter))


def shutdown_telemetry() -> None:
    """Flushes buffered BatchSpanProcessor spans cleanly on server shutdown."""
    if _TRACER_PROVIDER is not None:
        _TRACER_PROVIDER.shutdown()


def current_trace_id() -> str:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx and ctx.is_valid else "none"


def inject_trace_carrier() -> dict[str, str]:
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier


def extract_trace_context(carrier: dict[str, str]):
    return propagate.extract(carrier)
