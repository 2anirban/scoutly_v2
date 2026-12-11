"""
End-to-End Live Verification Script (Run against your running FastAPI + Docker Postgres + Jaeger stack!)
Usage:
  python scripts/verify_live_app.py
  $env:LIVE_AI_SCOUT="1"; python scripts/verify_live_app.py   # Also runs real Gemini + Tavily /scout!
"""
import math
import os
import time
import uuid

import httpx

BASE = os.getenv("APP_BASE_URL", "http://127.0.0.1:8000")
RUN_LIVE_SCOUT = os.getenv("LIVE_AI_SCOUT", "0").strip() == "1"
SAMPLE_COUNT = 20


def _signup_and_login(client: httpx.Client, name: str, prefix: str) -> tuple[int, dict[str, str]]:
    email = f"{prefix}_{uuid.uuid4().hex[:8]}@example.com"
    r1 = client.post(
        "/auth/signup",
        json={
            "full_name": name,
            "email": email,
            "password": "StrongPassword123!",
            "target_role": "Python FastAPI Backend Developer",
            "experience_level": "Mid-Level",
            "work_mode": "Remote",
            "preferred_location": "Remote",
            "skills": ["Python", "FastAPI", "PostgreSQL"],
        },
    )
    assert r1.status_code == 201, f"Signup failed: {r1.status_code} {r1.text}"
    cid = r1.json()["id"]

    r2 = client.post("/auth/login", json={"email": email, "password": "StrongPassword123!"})
    assert r2.status_code == 200, f"Login failed: {r2.status_code} {r2.text}"
    return cid, {"Authorization": f"Bearer {r2.json()['access_token']}"}


def main() -> None:
    with httpx.Client(base_url=BASE, timeout=60.0) as client:
        # 1. Health & Readiness + X-Trace-Id
        hz = client.get("/healthz")
        rz = client.get("/readyz")
        assert hz.status_code == 200 and rz.status_code == 200
        assert len(rz.headers.get("X-Trace-Id", "")) == 32
        print(f"[PASS] 1. /healthz & /readyz OK (trace_id={rz.headers['X-Trace-Id']})")

        # 2. Auth Signup & Login (Alice + Bob)
        alice_id, alice_headers = _signup_and_login(client, "Alice Dev", "alice")
        bob_id, bob_headers = _signup_and_login(client, "Bob Dev", "bob")
        print(f"[PASS] 2. Auth signup & Bearer JWT login OK (alice={alice_id}, bob={bob_id})")

        # 3. Anti-IDOR 403 + Null-PATCH 422
        idor = client.get(f"/candidates/{bob_id}", headers=alice_headers)
        assert idor.status_code == 403, f"SECURITY BUG! Expected 403 IDOR, got {idor.status_code}"
        assert len(idor.headers.get("X-Trace-Id", "")) == 32

        null_patch = client.patch(
            f"/candidates/{alice_id}", headers=alice_headers, json={"target_role": None}
        )
        assert null_patch.status_code == 422, f"Expected 422 on null PATCH, got {null_patch.status_code}"
        print(f"[PASS] 3. Anti-IDOR 403 (trace_id={idor.headers['X-Trace-Id']}) & null-PATCH 422 OK")

        # 4. Optional Live Gemini + Tavily AI Job Scout (with GenAI OTel Waterfall!)
        if RUN_LIVE_SCOUT:
            t0 = time.monotonic()
            scout = client.post(f"/candidates/{alice_id}/scout", headers=alice_headers)
            elapsed_s = time.monotonic() - t0
            assert scout.status_code == 200, f"/scout failed: {scout.status_code} {scout.text}"
            body = scout.json()
            scout_trace = scout.headers.get("X-Trace-Id", "none")
            print(
                f"[PASS] 4. Live AI /scout OK in {elapsed_s:.1f}s "
                f"(shadow={body['shadow']}, degraded={body['degraded']}, attempts={body['attempts_used']}, "
                f"jobs={len(body['jobs_found'])}, trace_id={scout_trace})"
            )
            print(f"       -> Paste this trace_id into Jaeger http://localhost:16686 : {scout_trace}")
        else:
            print("[SKIP] 4. Set $env:LIVE_AI_SCOUT='1' to also test live Gemini + Tavily /scout")

        # 5. Latency Budget Check: 20 live GET /jobs calls -> P95 < 200ms
        latencies_ms: list[float] = []
        last_jobs_trace = "none"
        for _ in range(SAMPLE_COUNT):
            t0 = time.monotonic()
            r = client.get(f"/candidates/{alice_id}/jobs", headers=alice_headers)
            assert r.status_code == 200
            latencies_ms.append((time.monotonic() - t0) * 1000)
            last_jobs_trace = r.headers.get("X-Trace-Id", "none")

        latencies_ms.sort()
        mean_ms = sum(latencies_ms) / len(latencies_ms)
        p50_ms = latencies_ms[math.ceil(0.50 * len(latencies_ms)) - 1]
        p95_ms = latencies_ms[math.ceil(0.95 * len(latencies_ms)) - 1]
        assert p95_ms < 200, f"PERF REGRESSION! GET /jobs P95={p95_ms:.1f}ms (budget: <200ms)"
        print(
            f"[PASS] 5. GET /jobs ({SAMPLE_COUNT} live calls): "
            f"Mean={mean_ms:.1f}ms | P50={p50_ms:.1f}ms | P95={p95_ms:.1f}ms (<200ms) | trace_id={last_jobs_trace}"
        )

        # 6. One-Way Door Delete Guard on Bob (403 -> approval -> 204)
        blocked_del = client.delete(f"/candidates/{bob_id}", headers=bob_headers)
        assert blocked_del.status_code == 403
        apr = client.post(f"/candidates/{bob_id}/delete-approval", headers=bob_headers)
        assert apr.status_code == 201
        ok_del = client.delete(
            f"/candidates/{bob_id}",
            headers={**bob_headers, "X-Approval-Id": apr.json()["approval_id"]},
        )
        assert ok_del.status_code == 204
        print("[PASS] 6. One-Way Door delete guard (403 -> approval -> 204) OK")

        # 7. Prometheus /metrics endpoint sanity check
        m = client.get("/metrics")
        assert m.status_code == 200 and "scoutly_requests_total" in m.text
        print("[PASS] 7. Prometheus /metrics endpoint serving Scoutly metrics OK")

    print("\nALL LIVE VERIFICATION CHECKS PASSED!")


if __name__ == "__main__":
    main()
