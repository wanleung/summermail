"""Tests for the summariser /run orchestration."""
import sqlite3
from datetime import date

from shared.config import local_today
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

SCHEMA = Path(__file__).parent.parent / "db" / "schema.sql"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "summariser.db")
    conn = sqlite3.connect(path)
    with open(SCHEMA) as f:
        conn.executescript(f.read())
    conn.execute(
        "INSERT INTO emails (id, thread_id, subject, sender_email, sender_name, "
        "received_at, body_text) VALUES ('e1','t','Subj','a@b.com','A',datetime('now'),'body')"
    )
    conn.execute(
        "INSERT INTO email_scores (email_id, total_score) VALUES ('e1', 90)"
    )
    conn.commit()
    conn.close()
    from shared.config import settings
    monkeypatch.setattr(settings, "db_path", path)
    return path


def _llm_response(text="## 🔴 Action Required\n**Subj** from A — thing."):
    response = MagicMock()
    response.choices[0].message.content = text
    return response


def test_run_passes_explicit_timeout_to_llm(db_path):
    """The digest call must carry its own timeout so it cannot outlive the caller's."""
    from summariser.main import run

    create = MagicMock(return_value=_llm_response())
    with patch("summariser.main.client.chat.completions.create", create), \
         patch("summariser.main.send_summary_email"):
        run()

    assert create.call_args.kwargs.get("timeout"), "no timeout passed to the LLM call"


def test_run_retries_after_a_failed_send(db_path):
    """A summary row left unsent must not block a later retry that day."""
    from summariser.main import run

    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO summaries (date, summary_text, email_count, sent_at) "
        "VALUES (?, 'stale text', 1, NULL)",
        (local_today().isoformat(),),
    )
    conn.commit()
    conn.close()

    send = MagicMock()
    with patch("summariser.main.client.chat.completions.create",
               return_value=_llm_response()), \
         patch("summariser.main.send_summary_email", send):
        result = run()

    assert result["status"] == "success"
    send.assert_called_once()


def test_run_skips_when_already_sent_today(db_path):
    """An already-delivered digest must not be sent twice."""
    from summariser.main import run

    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO summaries (date, summary_text, email_count, sent_at) "
        "VALUES (?, 'sent text', 1, datetime('now'))",
        (local_today().isoformat(),),
    )
    conn.commit()
    conn.close()

    send = MagicMock()
    with patch("summariser.main.send_summary_email", send):
        result = run()

    assert result["status"] == "skipped"
    send.assert_not_called()


def test_failed_send_keeps_unsent_summary_for_retry(db_path):
    """The generated text survives a send failure, marked unsent."""
    from summariser.main import run
    from fastapi import HTTPException

    with patch("summariser.main.client.chat.completions.create",
               return_value=_llm_response("digest body")), \
         patch("summariser.main.send_summary_email", side_effect=OSError("smtp down")):
        with pytest.raises(HTTPException):
            run()

    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT summary_text, sent_at FROM summaries").fetchone()
    conn.close()
    assert row == ("digest body", None)


def test_overlapping_run_is_skipped(db_path):
    """A second run while one is in progress must not send a second digest."""
    from summariser import main

    send = MagicMock()
    with main._run_lock, patch("summariser.main.send_summary_email", send):
        result = main.run()

    assert result["status"] == "skipped"
    send.assert_not_called()


def test_digest_is_dated_in_schedule_timezone(db_path, monkeypatch):
    """6 AM in Hong Kong is still yesterday in UTC; the digest must say today."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from shared.config import settings
    from summariser.main import run

    monkeypatch.setattr(settings, "schedule_timezone", "Pacific/Kiritimati")  # UTC+14
    expected = datetime.now(ZoneInfo("Pacific/Kiritimati")).date()

    send = MagicMock()
    with patch("summariser.main.client.chat.completions.create",
               return_value=_llm_response()), \
         patch("summariser.main.send_summary_email", send):
        run()

    assert send.call_args.args[2] == expected
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT date FROM summaries").fetchone()[0] == expected.isoformat()
    conn.close()


def test_digest_window_is_24_hours_not_two_calendar_days(db_path):
    """Mail from 30 hours ago is outside the window even if it was 'yesterday'."""
    from summariser.main import run

    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO emails (id, subject, sender_email, received_at) "
        "VALUES ('old','Old','o@b.com', strftime('%Y-%m-%dT%H:%M:%S+00:00','now','-30 hours'))"
    )
    conn.execute("INSERT INTO email_scores (email_id, total_score) VALUES ('old', 99)")
    conn.commit()
    conn.close()

    create = MagicMock(return_value=_llm_response())
    with patch("summariser.main.client.chat.completions.create", create), \
         patch("summariser.main.send_summary_email"):
        result = run()

    prompt = create.call_args.kwargs["messages"][1]["content"]
    assert "Old" not in prompt and "Subj" in prompt
    assert result["email_count"] == 1
