# FEATURE_MAP: Scoutly Backend

Plain-English map of every endpoint and user flow so any developer, AI agent, or fresh reviewer knows how to exercise the app:

| Endpoint | Auth | Plain-English Flow |
| :--- | :---: | :--- |
| `GET /healthz` | Public | Liveness probe — confirms Python is alive (never calls Postgres). |
| `GET /readyz` | Public | Readiness probe — runs `SELECT 1` against Postgres (`200` or `503`). |
| `GET /metrics` | Public | Exposes OpenTelemetry metrics in Prometheus text format (`P50`/`P95` histograms & counters). |
| `POST /auth/signup` | Public | Registers a new candidate (bcrypt password, case-insensitive unique email) -> `201`. |
| `POST /auth/login` | Public | Verifies email + password and returns a signed Bearer JWT -> `200`. |
| `GET /candidates/{id}` | Owner JWT | Returns the authenticated candidate's own profile (`403` if another user). |
| `PATCH /candidates/{id}` | Owner JWT | Partially updates candidate preferences (explicit `null` on required fields -> `422`). |
| `POST /candidates/{id}/delete-approval` | Owner JWT | Human out-of-band confirmation step — mints a single-use, 5-min `approval_id` bound to deleting that candidate. |
| `DELETE /candidates/{id}` | Owner JWT + `X-Approval-Id` | One-Way Door — deletes candidate & cascades job matches (`403` without valid approval token -> `204` with it). |
| `POST /candidates/{id}/scout` | Owner JWT | Runs bounded LangGraph AI Job Scout (with GenAI OTel spans, drift counters, SSRF/exfil sanitization, rate limit `429`, and 3-state `AGENT_SCOUT_MODE=off\|shadow\|live` rollout control) -> `200`. |
| `GET /candidates/{id}/jobs` | Owner JWT | Lists the candidate's saved job matches sorted by `match_score DESC` (optional `?status=` filter). |
| `PATCH /candidates/{id}/jobs/{job_id}/status` | Owner JWT | Updates a saved job's status (`discovered`, `saved`, `applied`, `interviewing`, `dismissed`). |
| `DELETE /candidates/{id}/jobs/{job_id}` | Owner JWT | Deletes a single saved job match belonging to that candidate. |