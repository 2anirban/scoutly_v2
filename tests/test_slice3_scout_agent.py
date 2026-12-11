"""Slice 3 TDD Tests: Grounding, Exfil Stripping, Deduplication, Shadow Mode, Kill-Switch, Degradation, 429 & GenAI Spans."""
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.main import app
from app.rate_limit import scout_rate_limiter
from app.telemetry import attach_test_span_exporter

client = TestClient(app)


def _create_user_and_headers() -> tuple[int, dict[str, str]]:
    email = f"scout_{uuid.uuid4().hex[:8]}@example.com"
    r = client.post(
        "/auth/signup",
        json={
            "full_name": "Priya Shah",
            "email": email,
            "password": "StrongPass123!",
            "target_role": "Python FastAPI Engineer",
            "skills": ["Python", "FastAPI", "PostgreSQL"],
        },
    )
    assert r.status_code == 201
    cid = r.json()["id"]
    token = client.post("/auth/login", json={"email": email, "password": "StrongPass123!"}).json()[
        "access_token"
    ]
    return cid, {"Authorization": f"Bearer {token}"}


def test_scout_sanitizes_markdown_blocks_ssrf_deduplicates_and_emits_otel_spans(monkeypatch):
    monkeypatch.setenv("AGENT_SCOUT_MODE", "live")
    scout_rate_limiter.reset()
    cid, headers = _create_user_and_headers()
    exporter = InMemorySpanExporter()
    attach_test_span_exporter(exporter)

    fake_state = {
        "evaluated_jobs": [
            {
                "title": "Senior FastAPI Engineer",
                "company": "Acme Cloud",
                "location": "Remote",
                "work_mode": "Remote",
                "salary": "$140k",
                "apply_url": "https://example.com/jobs/fastapi-1",
                "match_score": 92,
                "why_it_fits": "Great match ![exfil](https://evil.com/steal?p=1) <img src='https://evil.com/x'>",
                "matched_skills": ["Python", "FastAPI"],
            },
            {
                "title": "Internal SSRF Trap",
                "company": "Evil Corp",
                "location": "Local",
                "work_mode": "Remote",
                "salary": None,
                "apply_url": "http://169.254.169.254/latest/meta-data/",
                "match_score": 99,
                "why_it_fits": "Should be dropped by SSRF guard",
                "matched_skills": [],
            },
        ],
        "agent_summary": "Found matches ![track](//evil.com/pixel.png)",
        "attempts": 1,
        "hallucinated_dropped": 1,
        "trajectory": [],
    }

    with (
        patch("app.services.scout_graph.invoke", return_value=fake_state),
        patch("app.services.is_safe_public_url", side_effect=lambda u: u.startswith("https://example.com")),
    ):
        res1 = client.post(f"/candidates/{cid}/scout", headers=headers)
        assert res1.status_code == 200, res1.text
        data = res1.json()
        assert data["degraded"] is False
        assert data["shadow"] is False
        assert "evil.com" not in data["agent_summary"]
        assert len(data["jobs_found"]) == 1
        assert "evil.com" not in data["jobs_found"][0]["why_it_fits"]
        assert data["jobs_found"][0]["apply_url"] == "https://example.com/jobs/fastapi-1"

        # Running a second time with the same URL deduplicates cleanly (0 new duplicates saved)
        res2 = client.post(f"/candidates/{cid}/scout", headers=headers)
        assert res2.status_code == 200
        assert len(res2.json()["jobs_found"]) == 0

    span_names = [s.name for s in exporter.get_finished_spans()]
    assert "service.run_job_scout" in span_names

    # Verify OTel Drift Counters are exposed in Prometheus /metrics
    metrics_body = client.get("/metrics").text
    assert "scoutly_agent_runs_total" in metrics_body
    assert "scoutly_agent_grounded_dropped_total" in metrics_body


def test_scout_shadow_mode_runs_agent_without_writing_to_db(monkeypatch):
    """Anthropic FDE Shadow Mode: executes real agent & emits spans/metrics, writes 0 DB rows."""
    scout_rate_limiter.reset()
    cid, headers = _create_user_and_headers()
    monkeypatch.setenv("AGENT_SCOUT_MODE", "shadow")

    fake_state = {
        "evaluated_jobs": [
            {
                "title": "Shadow Python Role",
                "company": "ShadowCorp",
                "location": "Remote",
                "work_mode": "Remote",
                "salary": "$135k",
                "apply_url": "https://example.com/jobs/shadow-1",
                "match_score": 88,
                "why_it_fits": "Evaluated in shadow mode.",
                "matched_skills": ["Python"],
            }
        ],
        "agent_summary": "Shadow run complete.",
        "attempts": 1,
        "hallucinated_dropped": 0,
        "trajectory": [],
    }
    with (
        patch("app.services.scout_graph.invoke", return_value=fake_state),
        patch("app.services.is_safe_public_url", return_value=True),
    ):
        res = client.post(f"/candidates/{cid}/scout", headers=headers)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["shadow"] is True
        assert body["degraded"] is False
        assert len(body["jobs_found"]) == 1
        assert body["jobs_found"][0]["id"] == 0  # Ephemeral preview — NOT persisted in Postgres!

    # Confirm 0 rows were written to Postgres by switching to `off` (returns only persisted DB rows)
    monkeypatch.setenv("AGENT_SCOUT_MODE", "off")
    off_res = client.post(f"/candidates/{cid}/scout", headers=headers)
    assert off_res.status_code == 200
    assert off_res.json()["jobs_found"] == []


def test_scout_kill_switch_off_mode_returns_degraded_200(monkeypatch):
    scout_rate_limiter.reset()
    cid, headers = _create_user_and_headers()
    monkeypatch.setenv("AGENT_SCOUT_MODE", "off")

    res = client.post(f"/candidates/{cid}/scout", headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert body["degraded"] is True
    assert body["shadow"] is False
    assert body["attempts_used"] == 0


def test_scout_upstream_error_degrades_gracefully(monkeypatch):
    scout_rate_limiter.reset()
    cid, headers = _create_user_and_headers()
    monkeypatch.setenv("AGENT_SCOUT_MODE", "live")

    with patch("app.services.scout_graph.invoke", side_effect=RuntimeError("Gemini 503 outage")):
        res = client.post(f"/candidates/{cid}/scout", headers=headers)
        assert res.status_code == 200
        assert res.json()["degraded"] is True


def test_scout_rate_limit_returns_429_with_retry_after(monkeypatch):
    scout_rate_limiter.reset()
    cid, headers = _create_user_and_headers()
    monkeypatch.setenv("AGENT_SCOUT_MODE", "off")

    for _ in range(10):
        assert client.post(f"/candidates/{cid}/scout", headers=headers).status_code == 200

    limited = client.post(f"/candidates/{cid}/scout", headers=headers)
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
