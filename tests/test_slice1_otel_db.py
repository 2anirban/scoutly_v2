"""Slice 1 TDD Tests: OpenTelemetry 3 Pillars, Middleware (X-Trace-Id + 413), DB & Probes."""
import json
import logging

from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.main import app
from app.telemetry import OTelJsonFormatter, attach_test_span_exporter, redact_secrets

client = TestClient(app)


def test_healthz_returns_alive_and_trace_header():
    res = client.get("/healthz")
    assert res.status_code == 200
    assert res.json() == {"status": "alive"}
    trace_id = res.headers.get("X-Trace-Id", "")
    assert len(trace_id) == 32 and trace_id != "0" * 32


def test_readyz_checks_postgres():
    res = client.get("/readyz")
    assert res.status_code == 200
    assert res.json()["status"] == "ready"


def test_trace_id_present_on_error_responses():
    res = client.get("/does-not-exist")
    assert res.status_code == 404
    assert len(res.headers.get("X-Trace-Id", "")) == 32


def test_request_body_over_1mb_returns_413_with_trace_id():
    oversized = b"a" * (1_048_576 + 1024)
    res = client.post(
        "/healthz",
        content=oversized,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert res.status_code == 413
    assert len(res.headers.get("X-Trace-Id", "")) == 32


def test_otel_emits_spans_in_memory():
    exporter = InMemorySpanExporter()
    attach_test_span_exporter(exporter)

    res = client.get("/readyz")
    assert res.status_code == 200

    span_names = [s.name for s in exporter.get_finished_spans()]
    assert any("readyz" in name.lower() or "get" in name.lower() for name in span_names)


def test_prometheus_metrics_exposed_with_low_cardinality_labels():
    client.get("/healthz")
    res = client.get("/metrics")
    assert res.status_code == 200
    body = res.text
    assert "scoutly_requests_total" in body
    assert "scoutly_request_duration_seconds_bucket" in body
    # Cardinality Bomb Protection: unique IDs must NEVER be Prometheus metric labels!
    for forbidden_label in ("user_id=", "candidate_id=", "trace_id=", "email="):
        assert forbidden_label not in body


def test_json_logger_scrubs_all_secrets():
    raw = (
        "gemini=AIzaSyDummySecretKey123456789 "
        "tavily=tvly-SuperSecretKey98765 "
        "auth=Bearer my-secret-token.123 "
        "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature123 "
        "db=postgresql+psycopg2://postgres:MySecretPass@localhost:5433/scoutly"
    )
    cleaned = redact_secrets(raw)
    for leaked in ("AIzaSyDummy", "tvly-Super", "my-secret-token", "eyJhbGci", "MySecretPass"):
        assert leaked not in cleaned
    assert "[REDACTED]" in cleaned

    formatter = OTelJsonFormatter(service_name="scoutly-api")
    record = logging.LogRecord(
        name="scoutly.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Testing secret AIzaSyDummySecretKey123456789",
        args=(),
        exc_info=None,
    )
    parsed = json.loads(formatter.format(record))
    assert parsed["service"] == "scoutly-api"
    assert "AIzaSyDummy" not in parsed["msg"]
