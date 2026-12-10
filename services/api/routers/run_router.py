"""Pipeline trigger endpoints.

A full run (fetch, score every new email with the LLM, write the digest) can
take most of an hour, far longer than any browser or HTTP client waits. So
POST /run only starts the pipeline in a background thread and returns at once;
GET /run/status reports progress. A lock keeps manual and scheduled runs from
overlapping.
"""
import os
import threading
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from shared.config import settings

router = APIRouter(tags=["run"])

FETCHER_URL = os.getenv("FETCHER_URL", "http://fetcher:8001")
SCORER_URL = os.getenv("SCORER_URL", "http://scorer:8002")
SUMMARISER_URL = os.getenv("SUMMARISER_URL", "http://summariser:8003")

_lock = threading.Lock()
_state: dict = {
    "status": "idle",  # idle | running | success | error
    "step": None,
    "scope": None,
    "started_at": None,
    "finished_at": None,
    "results": {},
    "error": None,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _call(step: str, url: str, timeout: float, params: Optional[dict] = None) -> dict:
    _state["step"] = step
    try:
        r = httpx.post(url, params=params, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        raise RuntimeError(f"{step} failed: {e}") from e


def run_pipeline(scope: str) -> dict:
    """Run fetch → score → summarise synchronously. Raises RuntimeError on failure."""
    results = _state["results"]
    results["fetcher"] = _call(
        "fetcher", f"{FETCHER_URL}/run", settings.fetcher_run_timeout, {"scope": scope}
    )
    results["scorer"] = _call("scorer", f"{SCORER_URL}/run", settings.scorer_run_timeout)
    results["summariser"] = _call(
        "summariser", f"{SUMMARISER_URL}/run", settings.summariser_llm_timeout + 120
    )
    return results


def try_begin(scope: str) -> bool:
    """Claim the pipeline. False if a run is already in progress."""
    if not _lock.acquire(blocking=False):
        return False
    _state.update(
        status="running", step=None, scope=scope, started_at=_now(),
        finished_at=None, results={}, error=None,
    )
    return True


def execute(scope: str) -> None:
    """Run a claimed pipeline to completion, record the outcome, release the claim."""
    try:
        run_pipeline(scope)
        _state["status"] = "success"
    except Exception as e:
        _state["status"] = "error"
        _state["error"] = str(e)
        print(f"Pipeline run failed: {e}")
    finally:
        _state["step"] = None
        _state["finished_at"] = _now()
        _lock.release()


def pipeline_state() -> dict:
    return dict(_state, results=dict(_state["results"]))


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


@router.post("/run")
def trigger_run(request: Request, scope: Optional[str] = None):
    """Start the pipeline in the background."""
    scope = scope or settings.fetch_scope
    started = try_begin(scope)
    if started:
        threading.Thread(target=execute, args=(scope,), daemon=True, name="pipeline").start()

    if _wants_html(request):
        # the dashboard's Run Now button: go back and let the page show progress
        return RedirectResponse("/", status_code=303)
    if not started:
        return JSONResponse(
            {"status": "busy", "detail": "a run is already in progress", "run": pipeline_state()},
            status_code=409,
        )
    return JSONResponse({"status": "started", "scope": scope}, status_code=202)


@router.get("/run/status")
def run_status():
    """Report the current or most recent pipeline run."""
    return pipeline_state()
