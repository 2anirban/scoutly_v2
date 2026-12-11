"""
Real-Snapshot Quality Rubric Eval ("Hill-Climbing"):
- Default ($0 CI mode): verifies rubric logic, ordering, grounding, and snapshot schema cleanly.
- Live prompt hill-climbing: set LIVE_QUALITY_EVAL=1 to score real Gemini (`prompts/v1_evaluate_jobs.md`)
  against captured search snapshots whenever you edit prompts or upgrade models!
"""
import json
import os
from pathlib import Path
from unittest.mock import patch

from app.graph import EvaluatedJob, JobEvaluationResult, evaluate_and_rank_node

GOLDEN_PATH = Path(__file__).with_name("golden_cases.json")


def grade_ranking_against_rubric(evaluated_jobs: list[dict], rubric: dict) -> dict:
    urls_in_order = [j["apply_url"] for j in evaluated_jobs]
    top_url = rubric["must_rank_top_url"]
    below_url = rubric["must_rank_below_url"]

    top_present = top_url in urls_in_order
    top_job = next((j for j in evaluated_jobs if j["apply_url"] == top_url), None)
    top_score_ok = bool(top_job and top_job["match_score"] >= rubric["min_top_score"])

    if below_url in urls_in_order and top_present:
        order_ok = urls_in_order.index(top_url) < urls_in_order.index(below_url)
    else:
        order_ok = top_present

    expected_skills = {s.lower() for s in rubric.get("expected_skills_any", [])}
    matched_skills = {s.lower() for s in (top_job or {}).get("matched_skills", [])}
    skills_ok = bool(expected_skills & matched_skills)

    return {
        "top_present": top_present,
        "top_score_ok": top_score_ok,
        "order_ok": order_ok,
        "skills_ok": skills_ok,
        "passed": top_present and top_score_ok and order_ok and skills_ok,
    }


class _DeterministicRubricLLM:
    """Zero-cost stand-in for CI proving evaluate_and_rank_node sorts & preserves top-ranked matches."""

    def with_structured_output(self, _schema_cls, include_raw: bool = False):
        class _Runner:
            def invoke(self, _prompt: str):
                return JobEvaluationResult(
                    agent_summary="Ranked candidate matches from snapshot.",
                    jobs=[
                        EvaluatedJob(
                            title="Senior Java Spring Boot Engineer",
                            company="LegacyBank",
                            location="Dallas",
                            work_mode="On-site",
                            salary="Not disclosed",
                            apply_url="https://careers.legacybank.example/jobs/java-onsite",
                            match_score=25,
                            why_it_fits="Different stack and on-site only.",
                            matched_skills=[],
                        ),
                        EvaluatedJob(
                            title="Python FastAPI Backend Engineer",
                            company="CloudAI",
                            location="Remote",
                            work_mode="Remote",
                            salary="$130k-$150k",
                            apply_url="https://careers.cloudai.example/jobs/fastapi-remote",
                            match_score=94,
                            why_it_fits="Direct match for Remote Python, FastAPI, PostgreSQL.",
                            matched_skills=["Python", "FastAPI", "PostgreSQL"],
                        ),
                    ],
                )

        return _Runner()


def run_quality_evals() -> None:
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    snapshots = golden.get("ranking_snapshots", [])
    assert snapshots, "golden_cases.json must contain at least one ranking_snapshot!"

    live_mode = os.getenv("LIVE_QUALITY_EVAL", "0").strip() == "1"
    for case in snapshots:
        state = {
            "candidate_profile": case["candidate_profile"],
            "search_queries": [],
            "all_queries_used": [],
            "raw_results": case["raw_results"],
            "evaluated_jobs": [],
            "agent_summary": "",
            "attempts": 1,
            "hallucinated_dropped": 0,
            "trajectory": [],
        }
        if live_mode:
            out = evaluate_and_rank_node(state)
        else:
            with patch("app.graph.get_llm", return_value=_DeterministicRubricLLM()):
                out = evaluate_and_rank_node(state)

        verdict = grade_ranking_against_rubric(out["evaluated_jobs"], case["rubric"])
        assert verdict["passed"], f"Quality eval FAILED for {case['case_id']}: {verdict}"
        print(f"[PASS] Quality snapshot '{case['case_id']}' ({'LIVE Gemini' if live_mode else '$0 CI'}): {verdict}")

    print("\nALL QUALITY RUBRIC EVALS PASSED!")


if __name__ == "__main__":
    run_quality_evals()
