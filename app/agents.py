"""Foundry agent factory — three named agents share one AgentsClient + SP creds.

Generalizes the single-agent pattern from `embr-foundry-agent-sample/app/agent.py`
into a per-role factory. All three agents (planner, executor, reviewer) live in
the same Foundry project and use the same service-principal credential — Embr
has no per-agent identity scoping.

Platform finding: each `list_agents()`/`create_agent()` round-trip costs ~500ms-2s
of AAD + Foundry latency. With three agents created lazily on cold start, that
overhead scales linearly. No warm-pool primitive on Embr today.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache

from azure.ai.agents import AgentsClient
from azure.ai.agents.models import FunctionTool
from azure.core.credentials import TokenCredential
from azure.identity import ClientSecretCredential, DefaultAzureCredential

from .tools import FUNCTIONS

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Auth / client
# ---------------------------------------------------------------------------

def _build_credential() -> TokenCredential:
    tenant = os.environ.get("AZURE_TENANT_ID")
    client_id = os.environ.get("AZURE_CLIENT_ID")
    client_secret = os.environ.get("AZURE_CLIENT_SECRET")
    if tenant and client_id and client_secret:
        logger.info("auth: using ClientSecretCredential (sp client_id=%s)", client_id)
        return ClientSecretCredential(tenant_id=tenant, client_id=client_id, client_secret=client_secret)
    logger.info("auth: no SP env vars — falling back to DefaultAzureCredential")
    return DefaultAzureCredential()


def _endpoint() -> str:
    explicit = os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
    if explicit:
        return explicit.rstrip("/")
    base = os.environ.get("FOUNDRY_BASE_URL", "").rstrip("/")
    if not base:
        return ""
    for suffix in ("/openai/v1", "/openai"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


@lru_cache(maxsize=1)
def get_client() -> AgentsClient:
    endpoint = _endpoint()
    if not endpoint:
        raise RuntimeError("FOUNDRY_PROJECT_ENDPOINT or FOUNDRY_BASE_URL must be set")
    return AgentsClient(endpoint=endpoint, credential=_build_credential())


def get_model() -> str:
    return os.environ.get("FOUNDRY_MODEL_DEPLOYMENT", "gpt-5.4-mini-1")


def auth_mode() -> str:
    if os.environ.get("AZURE_CLIENT_ID") and os.environ.get("AZURE_CLIENT_SECRET"):
        return "client-secret"
    return "default-azure-credential"


# ---------------------------------------------------------------------------
# Agent definitions
# ---------------------------------------------------------------------------

PLANNER_NAME = "embr-multi-agent-planner"
EXECUTOR_NAME = "embr-multi-agent-executor"
REVIEWER_NAME = "embr-multi-agent-reviewer"

PLANNER_INSTRUCTIONS = """You are a Planner. Given a user task, decompose it into 1-5 concrete steps.
Output ONLY valid JSON in this exact shape: {"steps": ["step 1", "step 2", ...]}.
Each step must be self-contained so an Executor with `lookup_fact` and `do_math` tools
can complete it. Do not include any prose, markdown, or fences — just the JSON object.
If you receive prior reviewer feedback, use it to produce a better plan this iteration.""".strip()

EXECUTOR_INSTRUCTIONS = """You are an Executor. You are given a single step from a plan.
Carry it out using your tools when helpful, then reply with the result. Be concise.

Tools:
- lookup_fact(topic): returns canned facts about "Embr Corp" (try topics like
  departments, headcount, founded, mission, stack).
- do_math(expression): evaluates a simple arithmetic expression like "17 * 23 + 7".

Use a tool when the step needs a fact or a calculation. If the step is purely
narrative, just answer directly. Reply with one short paragraph.""".strip()

REVIEWER_INSTRUCTIONS = """You are a Reviewer. You will be given the original user task,
the plan that was produced, and the list of step results. Decide whether the result is
good enough to ship to the user.

Output ONLY valid JSON in this exact shape:
{"verdict": "ship" | "revise", "reason": "short explanation", "final_answer": "answer to the user"}

- "ship": the step results fully and correctly answer the task. `final_answer` should be
  the user-facing response synthesized from the step results.
- "revise": something is missing, wrong, or off-topic. `reason` becomes feedback the
  Planner uses to re-plan. Still fill in `final_answer` with your best current attempt
  in case max iterations is hit.

No prose outside the JSON. No markdown fences.""".strip()


# Function tools wired only into the Executor.
_EXECUTOR_TOOL_DEFS = FunctionTool(functions=set(FUNCTIONS.values()))


def _force_recreate() -> bool:
    return os.environ.get("EMBR_AGENT_FORCE_RECREATE", "").lower() in ("1", "true", "yes")


def _get_or_create(name: str, instructions: str, tool_defs: list | None) -> str:
    """Reuse an agent by name, or create one. Generalized over the three roles."""
    client = get_client()
    model = get_model()
    if not _force_recreate():
        try:
            for agent in client.list_agents():
                if agent.name == name:
                    logger.info("reusing existing agent id=%s name=%s", agent.id, agent.name)
                    return agent.id
        except Exception as exc:
            logger.warning("list_agents failed for %s (will try create): %s", name, exc)

    kwargs: dict = {"model": model, "name": name, "instructions": instructions}
    if tool_defs:
        kwargs["tools"] = tool_defs
    agent = client.create_agent(**kwargs)
    logger.info("created agent id=%s name=%s model=%s tools=%d",
                agent.id, agent.name, model, len(tool_defs or []))
    return agent.id


@lru_cache(maxsize=1)
def get_planner_id() -> str:
    return _get_or_create(PLANNER_NAME, PLANNER_INSTRUCTIONS, None)


@lru_cache(maxsize=1)
def get_executor_id() -> str:
    return _get_or_create(EXECUTOR_NAME, EXECUTOR_INSTRUCTIONS, _EXECUTOR_TOOL_DEFS.definitions)


@lru_cache(maxsize=1)
def get_reviewer_id() -> str:
    return _get_or_create(REVIEWER_NAME, REVIEWER_INSTRUCTIONS, None)


def get_all_agent_ids() -> dict[str, str]:
    """Materialize all three agents. Demonstrates the linear cold-start cost."""
    return {
        "planner_id": get_planner_id(),
        "executor_id": get_executor_id(),
        "reviewer_id": get_reviewer_id(),
    }


AGENT_NAMES = {
    "planner": PLANNER_NAME,
    "executor": EXECUTOR_NAME,
    "reviewer": REVIEWER_NAME,
}
