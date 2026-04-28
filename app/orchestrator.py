"""Planner → Executor → Reviewer orchestration loop.

This is the entire "multi-agent" coordination layer. It runs in-process on the
Embr app — there is no durable workflow primitive on Embr, so all inter-agent
state lives in app memory and is lost on restart. A long task (many iterations
× many executor steps) runs synchronously inside the request thread and risks
hitting ingress timeouts; see the worker sample for the related finding.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from azure.ai.agents.models import (
    MessageRole,
    RequiredFunctionToolCall,
    SubmitToolOutputsAction,
    ToolOutput,
)

from .agents import (
    get_client,
    get_executor_id,
    get_planner_id,
    get_reviewer_id,
)
from .tools import FUNCTIONS

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _status(s: Any) -> str:
    return (s.value if hasattr(s, "value") else str(s)).lower()


def _last_assistant_text(thread_id: str) -> str:
    for m in get_client().messages.list(thread_id=thread_id, order="desc", limit=1):
        for c in m.content or []:
            t = getattr(c, "text", None)
            if t and getattr(t, "value", None):
                return t.value
        break
    return ""


def _extract_json(text: str) -> dict:
    """Pull a JSON object out of an agent reply. Tolerates ```json fences."""
    if not text:
        raise ValueError("empty agent reply")
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fence.group(1) if fence else None
    if candidate is None:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError(f"no JSON object found in: {text[:200]}")
        candidate = text[start : end + 1]
    return json.loads(candidate)


def _run_agent_turn(
    agent_id: str,
    thread_id: str,
    user_message: str,
    *,
    resolve_tools: bool,
) -> dict[str, Any]:
    """Append a user message, run the agent, optionally resolve tool calls.

    Returns { run_id, status, steps, assistant_text, latency_ms }. `steps` is
    only populated when `resolve_tools=True` (i.e. for the Executor).
    """
    client = get_client()
    t0 = time.monotonic()

    client.messages.create(thread_id=thread_id, role=MessageRole.USER, content=user_message)
    run = client.runs.create(thread_id=thread_id, agent_id=agent_id)

    steps: list[dict[str, Any]] = []
    while True:
        run = client.runs.get(thread_id=thread_id, run_id=run.id)
        s = _status(run.status)
        if s in ("queued", "in_progress"):
            time.sleep(0.5)
            continue
        if (
            resolve_tools
            and s == "requires_action"
            and isinstance(run.required_action, SubmitToolOutputsAction)
        ):
            tool_outputs: list[ToolOutput] = []
            for call in run.required_action.submit_tool_outputs.tool_calls:
                if not isinstance(call, RequiredFunctionToolCall):
                    continue
                fn_name = call.function.name
                args_raw = call.function.arguments or "{}"
                try:
                    parsed = json.loads(args_raw) if args_raw else {}
                except Exception:
                    parsed = {}
                impl = FUNCTIONS.get(fn_name)
                if impl is None:
                    output = f"(no implementation for {fn_name})"
                else:
                    try:
                        output = impl(**parsed) if isinstance(parsed, dict) else impl(parsed)
                    except Exception as exc:
                        output = f"(error: {exc})"
                steps.append({"tool": fn_name, "args": parsed, "output": str(output)})
                tool_outputs.append(ToolOutput(tool_call_id=call.id, output=str(output)))
            client.runs.submit_tool_outputs(
                thread_id=thread_id, run_id=run.id, tool_outputs=tool_outputs
            )
            continue
        break

    return {
        "run_id": run.id,
        "agent_id": agent_id,
        "status": run.status.value if hasattr(run.status, "value") else str(run.status),
        "steps": steps,
        "assistant_text": _last_assistant_text(thread_id),
        "latency_ms": int((time.monotonic() - t0) * 1000),
    }


def _new_thread() -> str:
    return get_client().threads.create().id


def _drop_thread(thread_id: str) -> None:
    try:
        get_client().threads.delete(thread_id)
    except Exception as exc:
        logger.warning("delete thread %s failed: %s", thread_id, exc)


# ---------------------------------------------------------------------------
# Per-role wrappers
# ---------------------------------------------------------------------------

def run_planner(user_task: str, prior_feedback: str, thread_id: str) -> dict[str, Any]:
    if prior_feedback:
        prompt = (
            f"User task: {user_task}\n\n"
            f"Reviewer feedback from previous attempt: {prior_feedback}\n\n"
            "Produce a fresh plan as JSON {\"steps\": [...]}."
        )
    else:
        prompt = f"User task: {user_task}\n\nProduce a plan as JSON {{\"steps\": [...]}}."
    turn = _run_agent_turn(get_planner_id(), thread_id, prompt, resolve_tools=False)
    try:
        parsed = _extract_json(turn["assistant_text"])
        steps = parsed.get("steps") or []
        if not isinstance(steps, list):
            steps = []
    except Exception as exc:
        logger.warning("planner JSON parse failed: %s; raw=%r", exc, turn["assistant_text"][:300])
        steps = [user_task]
        parsed = {"steps": steps, "_parse_error": str(exc), "_raw": turn["assistant_text"]}
    return {
        "steps": steps,
        "raw": turn["assistant_text"],
        "parsed": parsed,
        "latency_ms": turn["latency_ms"],
        "run_id": turn["run_id"],
    }


def run_executor(step: str, thread_id: str) -> dict[str, Any]:
    return _run_agent_turn(get_executor_id(), thread_id, step, resolve_tools=True)


def run_reviewer(
    user_task: str,
    plan: dict[str, Any],
    step_results: list[dict[str, Any]],
    thread_id: str,
) -> dict[str, Any]:
    payload = {
        "task": user_task,
        "plan": plan.get("steps", []),
        "step_results": [
            {"step": r["step"], "result": r["result"]} for r in step_results
        ],
    }
    prompt = (
        "Review the following task, plan, and step results. Decide ship vs revise.\n\n"
        + json.dumps(payload, indent=2)
        + "\n\nReply with the JSON object specified in your instructions."
    )
    turn = _run_agent_turn(get_reviewer_id(), thread_id, prompt, resolve_tools=False)
    try:
        parsed = _extract_json(turn["assistant_text"])
        verdict = parsed.get("verdict", "revise")
        if verdict not in ("ship", "revise"):
            verdict = "revise"
        review = {
            "verdict": verdict,
            "reason": str(parsed.get("reason", "")),
            "final_answer": str(parsed.get("final_answer", "")),
        }
    except Exception as exc:
        logger.warning("reviewer JSON parse failed: %s; raw=%r", exc, turn["assistant_text"][:300])
        review = {
            "verdict": "revise",
            "reason": f"reviewer reply did not parse as JSON: {exc}",
            "final_answer": turn["assistant_text"],
        }
    review["latency_ms"] = turn["latency_ms"]
    review["run_id"] = turn["run_id"]
    review["raw"] = turn["assistant_text"]
    return review


# ---------------------------------------------------------------------------
# Top-level loop
# ---------------------------------------------------------------------------

def run_task(user_task: str, max_iterations: int = 2) -> dict[str, Any]:
    """Plan → execute steps → review. Loop up to `max_iterations` times."""
    max_iterations = max(1, min(int(max_iterations or 2), 5))
    t0 = time.monotonic()

    planner_thread = _new_thread()
    executor_thread = _new_thread()
    reviewer_thread = _new_thread()

    trace: dict[str, Any] = {"task": user_task, "iterations": []}
    feedback = ""
    final: dict[str, Any] | None = None

    try:
        for i in range(max_iterations):
            plan = run_planner(user_task, feedback, planner_thread)

            step_results: list[dict[str, Any]] = []
            for step in plan["steps"]:
                exec_res = run_executor(step, executor_thread)
                step_results.append({
                    "step": step,
                    "result": exec_res["assistant_text"],
                    "tool_steps": exec_res["steps"],
                    "latency_ms": exec_res["latency_ms"],
                    "run_id": exec_res["run_id"],
                })

            review = run_reviewer(user_task, plan, step_results, reviewer_thread)
            trace["iterations"].append({
                "iteration": i + 1,
                "plan": plan,
                "step_results": step_results,
                "review": review,
            })

            if review["verdict"] == "ship":
                final = {
                    "final_answer": review["final_answer"],
                    "verdict": "ship",
                    "iteration_count": i + 1,
                    "iterations": trace["iterations"],
                }
                break
            feedback = review["reason"] or "(no reason given)"

        if final is None:
            last_review = trace["iterations"][-1]["review"]
            final = {
                "final_answer": last_review["final_answer"],
                "verdict": "max-iterations",
                "iteration_count": max_iterations,
                "iterations": trace["iterations"],
            }
    finally:
        _drop_thread(planner_thread)
        _drop_thread(executor_thread)
        _drop_thread(reviewer_thread)

    final["latency_ms"] = int((time.monotonic() - t0) * 1000)
    final["task"] = user_task
    return final
