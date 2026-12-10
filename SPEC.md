# SPEC: Scoutly AI Job Finder + OpenTelemetry (v1)

## 1. Goal & Non-Goals
- **Goal:** Build a hardened FastAPI + PostgreSQL + LangGraph backend where candidates sign up/log in via Bearer JWT, manage job preferences, run a bounded AI job-scouting agent, and track job matches — with full **OpenTelemetry observability** (Jaeger traces, Prometheus `P50`/`P95` metrics, secret-scrubbed JSON logs) and **AI safety/verification guardrails**.
- **Non-Goals (v1):** No frontend UI, no automated email/Slack sending, no OAuth/SSO, no Redis cluster or Kubernetes deployment.

## 2. Data Shapes & Source of Truth
- **PostgreSQL (Alembic-managed, `app/models.py`):**
  - `candidates(id, full_name, email UNIQUE + LOWER(email) unique index, hashed_password, is_active, target_role, experience_level, work_mode, preferred_location, expected_salary, skills TEXT[], extra_preferences, created_at, updated_at)`
  - `job_matches(id, candidate_id FK CASCADE, title, company, location, work_mode, salary, apply_url, match_score CHECK 0..100, why_it_fits, matched_skills TEXT[], status, created_at, UNIQUE(candidate_id, apply_url))`
- **Pydantic v2 (`app/schemas.py`):** `CandidateSignup`, `LoginRequest`, `TokenResponse`, `CandidateUpdate`, `CandidateResponse`, `DeleteApprovalResponse`, `JobMatchResponse`, `JobMatchStatusUpdate`, `AgentScoutResponse`.

## 3. Acceptance Criteria *(Every Criterion Names Its Proof)*
1. **OpenTelemetry 3 Pillars + Drift Signals:** Every HTTP request emits an OTel trace (with SQLAlchemy child spans + LangGraph/GenAI spans on `/scout`), exposes `/metrics` with strictly low-cardinality labels (`route`, `status_code`, `method`, `mode`, `outcome`, `reason`) including agent drift counters (`scoutly_agent_runs_total`, `scoutly_agent_grounded_dropped_total`), returns `X-Trace-Id` on *all* status codes (`200`/`401`/`403`/`413`/`500`), and logs single-line JSON with `trace_id` and automatic secret scrubbing (`AIza...`, `tvly-...`, JWTs, DB passwords). `(check: pytest OTel tests + live Jaeger/Prometheus/Logs walkthrough)`
2. **Auth & Candidate CRUD:** Bcrypt signup with case-insensitive unique email (`409` on duplicate), Bearer JWT login (`>= 32`-byte `JWT_SECRET_KEY`, no hardcoded fallback), owner `GET`/`PATCH` (rejecting explicit `null` on `NOT NULL` fields with `422`). `(check: pytest + verify_live_app.py)`
3. **Anti-IDOR & Anti-BOLA:** Missing/bad JWT returns `401`; User A touching User B's candidate/jobs or a disabled (`is_active=False`) user returns `403` (or `404` for unowned `job_id`). `(check: pytest + verify_live_app.py)`
4. **One-Way Door (`DELETE /candidates/{id}`):** Hard-blocked (`403`) unless accompanied by a valid, single-use, TTL-bounded, payload-bound out-of-band human approval token (`X-Approval-Id`). `(check: pytest + verify_live_app.py)`
5. **Bounded & Safe AI Agent (`POST /candidates/{id}/scout`):** Pinned `gemini-2.5-flash` + versioned prompts (`prompts/v1_*.md`), `max_attempts <= 2`, `max_queries <= 2`, explicit timeouts, DB connection released (`db.rollback()`) before LLM call, URL grounding against Tavily results, SSRF + Markdown/HTML image exfiltration blocked, `SAVEPOINT` URL deduplication. `(check: pytest + security_evals + trajectory_evals + quality_evals + live run)`
6. **Rollout Safety, Resilience & Latency:** `/healthz` never touches DB; `/readyz` checks Postgres; `> 1 MB` request body returns `413`; `> 10 req/min` on `/scout` returns `429` with `Retry-After`; 3-state `AGENT_SCOUT_MODE=off | shadow | live` (`off` → `200 degraded: true`; `shadow` → runs live agent + OTel spans without DB writes, returning `shadow: true`; upstream error → `200 degraded: true`); 20 live `GET /jobs` calls achieve `P95 < 200ms`. `(check: pytest + verify_live_app.py + GitHub Actions CI)`

## 4. One-Way Doors & Budgets
- **One-Way Doors:** `DELETE /candidates/{id}` (cascades all job matches) -> HARD BLOCKED without out-of-band single-use human approval.
- **Budgets:** `GET /jobs` `P95 < 200ms`, agent `max_steps <= 8`, `max_attempts <= 2`, request body `<= 1 MB`, LLM timeout `20s`, Tavily timeout `15s`, Postgres connect timeout `5s`.