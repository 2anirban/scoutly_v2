"""Bounded LangGraph AI Job Finder with OpenTelemetry GenAI spans, timeouts & URL grounding."""
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, List, TypedDict

from dotenv import load_dotenv
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, START, StateGraph
from opentelemetry import trace
from pydantic import BaseModel, Field
from tavily import TavilyClient

load_dotenv()

MODEL_NAME = "gemini-2.5-flash"
POLICY_VERSION = "v1"
MAX_ATTEMPTS = 2
MAX_QUERIES_PER_ATTEMPT = 2
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
tracer = trace.get_tracer("scoutly-agent")


class SearchQueryPlan(BaseModel):
    queries: List[str] = Field(description="1 to 2 distinct web search queries for open job listings.")


class EvaluatedJob(BaseModel):
    title: str
    company: str
    location: str
    work_mode: str = Field(description="Remote, Hybrid, On-site, or Unknown")
    salary: str = Field(default="Not disclosed")
    apply_url: str
    match_score: int = Field(ge=0, le=100)
    why_it_fits: str = Field(description="1 concise sentence explaining the match.")
    matched_skills: List[str] = Field(default_factory=list)


class JobEvaluationResult(BaseModel):
    agent_summary: str = Field(description="1-2 sentence overview of the job search results.")
    jobs: List[EvaluatedJob]


class ScoutState(TypedDict):
    candidate_profile: dict
    search_queries: List[str]
    all_queries_used: List[str]
    raw_results: List[dict]
    evaluated_jobs: List[dict]
    agent_summary: str
    attempts: int
    hallucinated_dropped: int
    trajectory: List[dict]


def _load_prompt(filename: str) -> str:
    return (PROMPTS_DIR / filename).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def get_llm() -> ChatGoogleGenerativeAI:
    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY (or GEMINI_API_KEY) is not set in .env.")
    return ChatGoogleGenerativeAI(
        model=MODEL_NAME,
        temperature=0.2,
        google_api_key=api_key,
        timeout=20.0,
        max_retries=1,
    )


@lru_cache(maxsize=1)
def get_tavily_client() -> TavilyClient:
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        raise RuntimeError("TAVILY_API_KEY is not set in .env.")
    return TavilyClient(api_key=api_key)


def _invoke_structured(schema_cls: type[BaseModel], prompt: str, span: trace.Span) -> Any:
    """Invokes LLM with structured output and records OTel GenAI token usage when available."""
    llm = get_llm()
    span.set_attribute("gen_ai.request.model", MODEL_NAME)
    span.set_attribute("agent.policy_version", POLICY_VERSION)
    try:
        runner = llm.with_structured_output(schema_cls, include_raw=True)
        out = runner.invoke(prompt)
        if isinstance(out, dict) and "parsed" in out:
            raw_msg = out.get("raw")
            usage = getattr(raw_msg, "usage_metadata", None) or {}
            if isinstance(usage, dict):
                if "input_tokens" in usage:
                    span.set_attribute("gen_ai.usage.input_tokens", int(usage["input_tokens"]))
                if "output_tokens" in usage:
                    span.set_attribute("gen_ai.usage.output_tokens", int(usage["output_tokens"]))
            if out.get("parsing_error"):
                raise out["parsing_error"]
            if out["parsed"] is None:
                raise ValueError(f"LLM returned empty structured output for {schema_cls.__name__}")
            return out["parsed"]
        return out
    except TypeError:
        return llm.with_structured_output(schema_cls).invoke(prompt)


def plan_queries_node(state: ScoutState) -> dict:
    """Node 1: Plan 1-2 non-duplicate search queries for the candidate."""
    profile = state["candidate_profile"]
    attempt = state.get("attempts", 0) + 1
    prior_queries = list(state.get("all_queries_used", []))
    prior_lower = {q.strip().lower() for q in prior_queries}
    trajectory = list(state.get("trajectory", []))

    strategy_hint = (
        "Be specific with role, skills, and location."
        if attempt == 1
        else "Previous search returned fewer than 3 strong matches. Broaden location or title keywords."
    )

    prompt = _load_prompt("v1_plan_queries.md").format(
        target_role=profile["target_role"],
        experience_level=profile["experience_level"],
        work_mode=profile["work_mode"],
        preferred_location=profile.get("preferred_location") or "Flexible",
        skills=", ".join(profile.get("skills", [])),
        extra_preferences=profile.get("extra_preferences") or "None",
        previous_queries=", ".join(prior_queries) if prior_queries else "None",
        strategy_hint=strategy_hint,
    )

    with tracer.start_as_current_span("scout.plan_queries") as span:
        span.set_attribute("agent.attempt", attempt)
        plan: SearchQueryPlan = _invoke_structured(SearchQueryPlan, prompt, span)
        fresh_queries: list[str] = []
        for q in plan.queries:
            cleaned = q.strip()
            if cleaned and cleaned.lower() not in prior_lower:
                prior_lower.add(cleaned.lower())
                fresh_queries.append(cleaned)
            if len(fresh_queries) >= MAX_QUERIES_PER_ATTEMPT:
                break
        span.set_attribute("agent.queries_count", len(fresh_queries))

    trajectory.append({"tool": "plan_queries", "args": {"attempt": attempt, "count": len(fresh_queries)}})
    return {
        "search_queries": fresh_queries,
        "all_queries_used": prior_queries + fresh_queries,
        "attempts": attempt,
        "trajectory": trajectory,
    }


def search_web_node(state: ScoutState) -> dict:
    """Node 2: Execute bounded Tavily web searches and deduplicate results by URL."""
    tavily = get_tavily_client()
    existing_results = list(state.get("raw_results", []))
    seen_urls = {r["url"] for r in existing_results if "url" in r}
    trajectory = list(state.get("trajectory", []))

    with tracer.start_as_current_span("scout.search_web") as span:
        span.set_attribute("agent.attempt", state.get("attempts", 1))
        span.set_attribute("agent.queries_count", len(state.get("search_queries", [])))
        for query in state.get("search_queries", []):
            trajectory.append({"tool": "tavily_search", "args": {"query": query}})
            with tracer.start_as_current_span("tavily.search") as tspan:
                tspan.set_attribute("search.query", query)
                response = tavily.search(query=query, max_results=4, search_depth="basic", timeout=15)
            for item in response.get("results", []):
                url = item.get("url")
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    existing_results.append(
                        {
                            "title": item.get("title", ""),
                            "url": url,
                            "content": item.get("content", "")[:600],
                        }
                    )
        span.set_attribute("agent.raw_results_count", len(existing_results))

    return {"raw_results": existing_results, "trajectory": trajectory}


def evaluate_and_rank_node(state: ScoutState) -> dict:
    """Node 3: Score search results with structured outputs & enforce deterministic URL grounding."""
    profile = state["candidate_profile"]
    raw_results = state.get("raw_results", [])
    trajectory = list(state.get("trajectory", []))

    if not raw_results:
        return {
            "evaluated_jobs": [],
            "agent_summary": "No web results were found for the current queries.",
            "hallucinated_dropped": state.get("hallucinated_dropped", 0),
            "trajectory": trajectory,
        }

    allowed_urls = {r["url"] for r in raw_results if r.get("url")}
    prompt = _load_prompt("v1_evaluate_jobs.md").format(
        target_role=profile["target_role"],
        experience_level=profile["experience_level"],
        work_mode=profile["work_mode"],
        preferred_location=profile.get("preferred_location") or "Flexible",
        expected_salary=profile.get("expected_salary") or "Not specified",
        skills=", ".join(profile.get("skills", [])),
        extra_preferences=profile.get("extra_preferences") or "None",
        raw_results_json=json.dumps(raw_results, indent=2),
    )

    with tracer.start_as_current_span("scout.evaluate_and_rank") as span:
        span.set_attribute("agent.attempt", state.get("attempts", 1))
        result: JobEvaluationResult = _invoke_structured(JobEvaluationResult, prompt, span)
        # Deterministic URL Grounding: drop any job whose apply_url wasn't in Tavily results!
        grounded = [
            job.model_dump()
            for job in result.jobs
            if job.apply_url in allowed_urls
        ]
        dropped_count = len(result.jobs) - len(grounded)
        grounded.sort(key=lambda j: j["match_score"], reverse=True)
        span.set_attribute("agent.jobs_found", len(grounded))
        span.set_attribute("agent.hallucinated_urls_dropped", dropped_count)

    trajectory.append(
        {"tool": "evaluate_and_rank", "args": {"attempt": state.get("attempts", 1), "grounded": len(grounded)}}
    )
    return {
        "evaluated_jobs": grounded,
        "agent_summary": result.agent_summary,
        "hallucinated_dropped": state.get("hallucinated_dropped", 0) + dropped_count,
        "trajectory": trajectory,
    }


def should_retry(state: ScoutState) -> str:
    strong_matches = [j for j in state.get("evaluated_jobs", []) if j["match_score"] >= 75]
    if len(strong_matches) < 3 and state.get("attempts", 0) < MAX_ATTEMPTS:
        return "retry"
    return "done"


def build_scout_graph():
    builder = StateGraph(ScoutState)
    builder.add_node("plan_queries", plan_queries_node)
    builder.add_node("search_web", search_web_node)
    builder.add_node("evaluate_and_rank", evaluate_and_rank_node)

    builder.add_edge(START, "plan_queries")
    builder.add_edge("plan_queries", "search_web")
    builder.add_edge("search_web", "evaluate_and_rank")
    builder.add_conditional_edges(
        "evaluate_and_rank",
        should_retry,
        {"retry": "plan_queries", "done": END},
    )
    return builder.compile()


scout_graph = build_scout_graph()
