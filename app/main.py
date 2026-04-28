"""FastAPI entry point — Embr × Foundry multi-agent (planner-executor-reviewer)."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agents import (
    AGENT_NAMES,
    auth_mode,
    get_all_agent_ids,
    get_model,
)
from .orchestrator import run_task

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("embr-foundry-multi-agent-sample")

app = FastAPI(title="Embr × Foundry — Multi-Agent (Planner / Executor / Reviewer)")

STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class RunBody(BaseModel):
    task: str = Field(..., min_length=1)
    max_iterations: int | None = Field(default=2, ge=1, le=5)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/api/config")
def config() -> dict:
    base = os.environ.get("FOUNDRY_PROJECT_ENDPOINT") or os.environ.get("FOUNDRY_BASE_URL", "")
    host = ""
    if base:
        try:
            from urllib.parse import urlparse
            host = urlparse(base).hostname or ""
        except Exception:
            host = ""
    return {
        "model": get_model(),
        "shape": "Foundry Agents SDK · planner-executor-reviewer (3 agents)",
        "auth_mode": auth_mode(),
        "foundry_host": host,
        "configured": bool(base),
        "agent_names": AGENT_NAMES,
    }


@app.get("/api/agents")
def agents_info() -> dict:
    """Materialize all three agents (creates on first call). Surfaces 3x cold-start cost."""
    try:
        return get_all_agent_ids()
    except Exception as exc:
        logger.exception("get_all_agent_ids failed")
        raise HTTPException(status_code=500, detail={
            "error": "agent_init_failed",
            "type": type(exc).__name__,
            "message": str(exc),
            "hint": (
                "Foundry Agents requires AAD. Set AZURE_TENANT_ID, AZURE_CLIENT_ID, "
                "AZURE_CLIENT_SECRET on this Embr environment, or run locally with `az login`."
            ),
        })


@app.post("/api/run")
def run(body: RunBody) -> dict:
    try:
        result = run_task(body.task, body.max_iterations or 2)
        return result
    except Exception as exc:
        logger.exception("run_task failed")
        raise HTTPException(status_code=500, detail={
            "error": "run_failed",
            "type": type(exc).__name__,
            "message": str(exc),
        })


@app.get("/")
def root() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
