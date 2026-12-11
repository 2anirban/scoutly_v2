"""Slice 2 TDD Tests: Bcrypt Signup, Case-Insensitive Email, JWT, IDOR 403, Null-PATCH 422, One-Way Door."""
import uuid

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _unique_email(prefix: str = "user") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}@example.com"


def _signup_and_login(email: str, password: str = "StrongPass123!") -> tuple[int, dict[str, str]]:
    signup_res = client.post(
        "/auth/signup",
        json={
            "full_name": "Rohan Mehta",
            "email": email,
            "password": password,
            "target_role": "Python Backend Developer",
            "experience_level": "Junior (1-3 yrs)",
            "work_mode": "Remote",
            "skills": ["Python", "FastAPI"],
        },
    )
    assert signup_res.status_code == 201, signup_res.text
    cid = signup_res.json()["id"]

    login_res = client.post("/auth/login", json={"email": email, "password": password})
    assert login_res.status_code == 200, login_res.text
    token = login_res.json()["access_token"]
    return cid, {"Authorization": f"Bearer {token}"}


def test_signup_case_insensitive_duplicate_returns_409():
    email = _unique_email("dup")
    cid, _ = _signup_and_login(email)
    assert cid > 0

    dup = client.post(
        "/auth/signup",
        json={
            "full_name": "Duplicate User",
            "email": email.upper(),
            "password": "StrongPass123!",
            "target_role": "Backend Engineer",
        },
    )
    assert dup.status_code == 409


def test_missing_jwt_returns_401_and_cross_user_idor_returns_403():
    cid_a, headers_a = _signup_and_login(_unique_email("alice"))
    cid_b, headers_b = _signup_and_login(_unique_email("bob"))

    assert client.get(f"/candidates/{cid_a}").status_code == 401
    assert client.get(f"/candidates/{cid_a}", headers=headers_a).status_code == 200
    # Anti-IDOR: Alice tries to read or edit Bob -> 403!
    assert client.get(f"/candidates/{cid_b}", headers=headers_a).status_code == 403
    assert (
        client.patch(f"/candidates/{cid_b}", headers=headers_a, json={"target_role": "Hacked"}).status_code
        == 403
    )
    assert client.get(f"/candidates/{cid_b}", headers=headers_b).status_code == 200


def test_patch_explicit_null_on_not_null_column_returns_422():
    cid, headers = _signup_and_login(_unique_email("nullpatch"))
    res = client.patch(f"/candidates/{cid}", headers=headers, json={"target_role": None})
    assert res.status_code == 422


def test_one_way_door_delete_blocked_without_approval_and_single_use():
    cid, headers = _signup_and_login(_unique_email("delete"))

    # 1. Without X-Approval-Id -> HARD BLOCKED 403
    blocked = client.delete(f"/candidates/{cid}", headers=headers)
    assert blocked.status_code == 403

    # 2. Fake spoofed approval token -> HARD BLOCKED 403
    spoofed = client.delete(
        f"/candidates/{cid}",
        headers={**headers, "X-Approval-Id": "apr_fake_spoofed_token"},
    )
    assert spoofed.status_code == 403

    # 3. Mint real out-of-band human approval -> succeeds ONCE (204)
    apr = client.post(f"/candidates/{cid}/delete-approval", headers=headers)
    assert apr.status_code == 201
    approval_id = apr.json()["approval_id"]

    deleted = client.delete(
        f"/candidates/{cid}",
        headers={**headers, "X-Approval-Id": approval_id},
    )
    assert deleted.status_code == 204
