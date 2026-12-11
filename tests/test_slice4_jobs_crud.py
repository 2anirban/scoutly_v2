"""Slice 4 TDD Tests: Job Matches CRUD (List/Filter/Sort, Status PATCH, Delete) + Anti-BOLA."""
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.rate_limit import scout_rate_limiter

client = TestClient(app)


def _create_user() -> tuple[int, dict[str, str]]:
    email = f"jobs_{uuid.uuid4().hex[:8]}@example.com"
    r = client.post(
        "/auth/signup",
        json={
            "full_name": "Arjun Nair",
            "email": email,
            "password": "StrongPass123!",
            "target_role": "Backend Engineer",
            "skills": ["Python"],
        },
    )
    cid = r.json()["id"]
    token = client.post("/auth/login", json={"email": email, "password": "StrongPass123!"}).json()[
        "access_token"
    ]
    return cid, {"Authorization": f"Bearer {token}"}


def test_jobs_crud_lifecycle_and_anti_bola(monkeypatch):
    monkeypatch.setenv("AGENT_SCOUT_MODE", "live")
    scout_rate_limiter.reset()
    cid_a, headers_a = _create_user()
    cid_b, headers_b = _create_user()

    fake_state = {
        "evaluated_jobs": [
            {
                "title": "Job Low",
                "company": "Beta",
                "location": "Remote",
                "work_mode": "Remote",
                "salary": None,
                "apply_url": "https://example.com/jobs/low",
                "match_score": 70,
                "why_it_fits": "Good fit",
                "matched_skills": ["Python"],
            },
            {
                "title": "Job High",
                "company": "Alpha",
                "location": "Remote",
                "work_mode": "Remote",
                "salary": "$150k",
                "apply_url": "https://example.com/jobs/high",
                "match_score": 95,
                "why_it_fits": "Best fit",
                "matched_skills": ["Python"],
            },
        ],
        "agent_summary": "Found 2 jobs.",
        "attempts": 1,
        "hallucinated_dropped": 0,
        "trajectory": [],
    }
    with (
        patch("app.services.scout_graph.invoke", return_value=fake_state),
        patch("app.services.is_safe_public_url", return_value=True),
    ):
        assert client.post(f"/candidates/{cid_a}/scout", headers=headers_a).status_code == 200

    # 1. List sorted by match_score DESC
    listed = client.get(f"/candidates/{cid_a}/jobs", headers=headers_a)
    assert listed.status_code == 200
    jobs = listed.json()
    assert len(jobs) == 2
    assert jobs[0]["match_score"] == 95
    job_id = jobs[0]["id"]

    # 2. Anti-BOLA: User B cannot view, update, or delete User A's job!
    assert client.get(f"/candidates/{cid_a}/jobs", headers=headers_b).status_code == 403
    assert (
        client.patch(
            f"/candidates/{cid_b}/jobs/{job_id}/status",
            headers=headers_b,
            json={"status": "applied"},
        ).status_code
        == 404
    )
    assert client.delete(f"/candidates/{cid_b}/jobs/{job_id}", headers=headers_b).status_code == 404

    # 3. Owner updates status + filters by ?status=applied
    upd = client.patch(
        f"/candidates/{cid_a}/jobs/{job_id}/status",
        headers=headers_a,
        json={"status": "applied"},
    )
    assert upd.status_code == 200
    assert upd.json()["status"] == "applied"

    filtered = client.get(f"/candidates/{cid_a}/jobs?status=applied", headers=headers_a)
    assert filtered.status_code == 200
    assert len(filtered.json()) == 1

    # 4. Owner deletes job match
    deleted = client.delete(f"/candidates/{cid_a}/jobs/{job_id}", headers=headers_a)
    assert deleted.status_code == 204
    assert len(client.get(f"/candidates/{cid_a}/jobs", headers=headers_a).json()) == 1
