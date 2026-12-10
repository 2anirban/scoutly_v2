# AGENTS.md

## Golden Workflow
1. Read `SPEC.md` and `FEATURE_MAP.md` first. State a short plan before editing.
2. Build in small vertical slices (<300 lines per PR). Write failing tests first (TDD).
3. Never use `Base.metadata.create_all()` in production — use Alembic migrations.
4. Keep Prometheus metric labels strictly low-cardinality (`route`, `status_code`, `method` only).
5. Done means PROVEN: run `ruff check .`, `pytest -v`, evals, and live verification, showing raw output.

## Anti-Rationalization Table *(Shortcuts Are FORBIDDEN)*
| Excuse | Hard Rule |
| :--- | :--- |
| "Unit tests passed, so I don't need to boot the server." | **FORBIDDEN.** Prove it live against FastAPI + Postgres + Jaeger/Prometheus. |
| "I'll weaken or delete this failing test so CI goes green." | **FORBIDDEN.** Fix the root cause. |
| "I'll add timeouts, OTel spans, or AuthZ later." | **FORBIDDEN.** Every outbound call gets `timeout=`; enforce owner JWT & OTel now. |
| "I'll just put AuthZ inside the LLM system prompt." | **FORBIDDEN.** Enforce tenant/owner AuthZ in deterministic Python/SQL. |