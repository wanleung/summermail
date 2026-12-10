"""Tests for the background pipeline runner."""
import threading
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def run_app(tmp_path, monkeypatch):
    from shared.config import settings
    from shared.database import get_db, init_db

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "t.db"))
    conn = get_db()
    init_db(conn)
    conn.close()

    from api.routers import run_router
    run_router._state.update(status="idle", results={}, error=None)
    yield run_router
    assert not run_router._lock.locked(), "test left the pipeline lock held"


def _wait_idle(run_router, timeout=5):
    deadline = time.time() + timeout
    while run_router._lock.locked() and time.time() < deadline:
        time.sleep(0.01)


def test_post_run_returns_immediately_and_runs_in_background(run_app):
    from api.main import app

    gate = threading.Event()

    def slow_pipeline(scope):
        gate.wait(5)
        return {}

    with patch.object(run_app, "run_pipeline", side_effect=slow_pipeline):
        with TestClient(app) as client:
            r = client.post("/run")
            assert r.status_code == 202
            assert client.get("/run/status").json()["status"] == "running"

            busy = client.post("/run")
            assert busy.status_code == 409

            gate.set()
            _wait_idle(run_app)
            assert client.get("/run/status").json()["status"] == "success"


def test_failed_step_is_reported_in_status(run_app):
    from api.main import app

    with patch.object(run_app, "run_pipeline", side_effect=RuntimeError("scorer failed: boom")):
        with TestClient(app) as client:
            client.post("/run")
            _wait_idle(run_app)
            status = client.get("/run/status").json()
    assert status["status"] == "error"
    assert "scorer failed" in status["error"]


def test_run_now_button_redirects_to_dashboard(run_app):
    from api.main import app

    with patch.object(run_app, "run_pipeline", return_value={}):
        with TestClient(app) as client:
            r = client.post("/run", headers={"Accept": "text/html"}, follow_redirects=False)
            _wait_idle(run_app)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_scheduled_run_skips_while_manual_run_holds_lock(run_app):
    from api.main import scheduled_run

    assert run_app.try_begin("24h")
    try:
        with patch.object(run_app, "run_pipeline") as pipeline:
            scheduled_run()
        pipeline.assert_not_called()
    finally:
        run_app._lock.release()


def _finished_run(run_app, results=None, exc=None):
    with patch.object(run_app, "run_pipeline") as pipeline, \
         patch.object(run_app.alerts, "send_alert") as send:
        if exc:
            pipeline.side_effect = exc
        else:
            def fill(scope):
                run_app._state["results"].update(results or {})
            pipeline.side_effect = fill
        assert run_app.try_begin("24h")
        run_app.execute("24h")
    return send


def test_alert_when_scoring_fails(run_app):
    send = _finished_run(run_app, {"scorer": {
        "emails_scored": 3, "emails_failed": 567,
        "first_error": "NotFoundError: model 'ollama/qwen3.8' not found",
    }})
    send.assert_called_once()
    subject, body = send.call_args.args
    assert "567 of 570" in subject
    assert "qwen3.8' not found" in body


def test_alert_when_a_step_fails(run_app):
    send = _finished_run(run_app, exc=RuntimeError("fetcher failed: login refused"))
    send.assert_called_once()
    assert "login refused" in send.call_args.args[1]


def test_no_alert_on_clean_run(run_app):
    send = _finished_run(run_app, {"scorer": {"emails_scored": 5, "emails_failed": 0}})
    send.assert_not_called()


def test_alert_failure_does_not_break_the_runner(run_app):
    with patch.object(run_app, "run_pipeline", side_effect=RuntimeError("x")), \
         patch.object(run_app.alerts, "send_alert", side_effect=OSError("smtp down")):
        assert run_app.try_begin("24h")
        run_app.execute("24h")
    assert run_app.pipeline_state()["status"] == "error"
