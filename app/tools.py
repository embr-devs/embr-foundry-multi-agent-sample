"""Function tools used by the Executor agent.

Both run on the Embr side — Foundry emits `requires_action` and the orchestrator
resolves the call locally, then submits `ToolOutput` back.
"""

from __future__ import annotations

import ast
import operator


# ---------------------------------------------------------------------------
# lookup_fact — canned facts about "Embr Corp"
# ---------------------------------------------------------------------------

_FACTS: dict[str, str] = {
    "departments": "Embr Corp has 7 departments: Platform, Runtime, Foundry Integrations, Developer Experience, Security, SRE, and GTM.",
    "headcount": "Embr Corp employs 412 people across 4 offices (Redmond, Dublin, Tokyo, São Paulo).",
    "founded": "Embr Corp was founded in 2023 as a NextGen PaaS spinout.",
    "mission": "Embr Corp's mission is to make `git push` to production take under 90 seconds for any stack.",
    "stack": "Embr Corp's control plane runs on .NET 10, Cosmos DB, AKS, and YARP; user apps run on per-tenant AKS pods.",
}


def lookup_fact(topic: str) -> str:
    """Look up a canned fact about Embr Corp by topic keyword."""
    if not topic:
        return "no topic provided"
    key = topic.strip().lower()
    if key in _FACTS:
        return _FACTS[key]
    for k, v in _FACTS.items():
        if k in key or key in k:
            return v
    return f"no fact found for topic '{topic}'. known topics: {', '.join(_FACTS.keys())}"


# ---------------------------------------------------------------------------
# do_math — safe arithmetic via ast walk
# ---------------------------------------------------------------------------

_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _eval_node(node: ast.AST) -> float:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval_node(node.operand))
    raise ValueError(f"unsupported expression node: {type(node).__name__}")


def do_math(expression: str) -> str:
    """Evaluate a simple arithmetic expression. Returns the result or 'could not evaluate'."""
    if not expression or not isinstance(expression, str):
        return "could not evaluate"
    try:
        tree = ast.parse(expression.strip(), mode="eval")
        result = _eval_node(tree.body)
        if isinstance(result, float) and result.is_integer():
            result = int(result)
        return str(result)
    except Exception:
        return "could not evaluate"


FUNCTIONS = {
    "lookup_fact": lookup_fact,
    "do_math": do_math,
}
