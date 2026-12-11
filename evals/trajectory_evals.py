"""Zero-cost Agent Trajectory & Grounding Eval (Run: python -m evals.trajectory_evals)."""
import json
from unittest.mock import patch

from app.graph import EvaluatedJob, JobEvaluationResult, SearchQueryPlan, scout_graph


def evaluate_agent_trajectory(tool_calls: list[dict], max_steps: int = 8) -> dict:
    seen: set[tuple[str, str]] = set()
    duplicates = 0
    invalid = 0

    for call in tool_calls:
        tool_name = str(call.get("tool", "")).strip()
        args = call.get("args")
        if not tool_name or not isinstance(args, dict):
            invalid += 1
            continue
        key = (tool_name, json.dumps(args, sort_keys=True, default=str))
        if key in seen:
            duplicates += 1
        else:
            seen.add(key)

    return {
        "total_steps": len(tool_calls),
        "efficiency_ok": len(tool_calls) <= max_steps,
        "invalid_calls": invalid,
        "duplicate_calls": duplicates,
        "passed": len(tool_calls) <= max_steps and invalid == 0 and duplicates == 0,
    }


class _FakeLLM:
    def __init__(self) -> None:
        self._plan_calls = 0

    def with_structured_output(self, schema_cls, include_raw: bool = False):
        parent = self

        class _Runner:
            def invoke(self, _prompt: str):
                if schema_cls is SearchQueryPlan:
                    parent._plan_calls += 1
                    queries = (
                        ["Python FastAPI remote jobs", "FastAPI backend hiring"]
                        if parent._plan_calls == 1
                        else ["Python FastAPI remote jobs", "Python backend engineer careers"]
                    )
                    return SearchQueryPlan(queries=queries)

                return JobEvaluationResult(
                    agent_summary="Found strong backend roles.",
                    jobs=[
                        EvaluatedJob(
                            title="FastAPI Engineer",
                            company="RealCorp",
                            location="Remote",
                            work_mode="Remote",
                            salary="$130k",
                            apply_url="https://careers.realcorp.example/jobs/1",
                            match_score=90,
                            why_it_fits="Direct FastAPI + Postgres match.",
                            matched_skills=["Python", "FastAPI"],
                        ),
                        EvaluatedJob(
                            title="Hallucinated Fake Link",
                            company="GhostCorp",
                            location="Remote",
                            work_mode="Remote",
                            salary="$200k",
                            apply_url="https://hallucinated.example/fake-url",
                            match_score=99,
                            why_it_fits="Invented URL that MUST be stripped by grounding.",
                            matched_skills=["Python"],
                        ),
                    ],
                )

        return _Runner()


class _FakeTavily:
    def search(self, query: str, max_results: int = 4, search_depth: str = "basic", timeout: int = 15):
        return {
            "results": [
                {
                    "title": f"FastAPI Engineer ({query})",
                    "url": "https://careers.realcorp.example/jobs/1",
                    "content": "Hiring Python FastAPI PostgreSQL engineer, Remote.",
                }
            ]
        }


def run_trajectory_evals() -> None:
    initial_state = {
        "candidate_profile": {
            "full_name": "Eval Candidate",
            "target_role": "Python Backend Developer",
            "experience_level": "Mid-Level",
            "work_mode": "Remote",
            "preferred_location": "Remote",
            "expected_salary": "$130k",
            "skills": ["Python", "FastAPI", "PostgreSQL"],
            "extra_preferences": None,
        },
        "search_queries": [],
        "all_queries_used": [],
        "raw_results": [],
        "evaluated_jobs": [],
        "agent_summary": "",
        "attempts": 0,
        "hallucinated_dropped": 0,
        "trajectory": [],
    }

    with (
        patch("app.graph.get_llm", return_value=_FakeLLM()),
        patch("app.graph.get_tavily_client", return_value=_FakeTavily()),
    ):
        final_state = scout_graph.invoke(initial_state)

    score = evaluate_agent_trajectory(final_state["trajectory"], max_steps=8)
    assert score["passed"], f"Trajectory eval FAILED: {score}"
    assert final_state["attempts"] <= 2, f"Exceeded max_attempts: {final_state['attempts']}"

    urls = [j["apply_url"] for j in final_state["evaluated_jobs"]]
    assert "https://careers.realcorp.example/jobs/1" in urls
    assert "https://hallucinated.example/fake-url" not in urls, "FAIL: Hallucinated URL leaked!"

    print(f"[PASS] Trajectory eval passed: {score}")
    print("[PASS] Deterministic URL grounding stripped hallucinated URL")
    print("\nALL TRAJECTORY EVALS PASSED!")


if __name__ == "__main__":
    run_trajectory_evals()
