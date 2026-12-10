"""Tests for alert emails."""
from unittest.mock import MagicMock, patch


def test_send_alert_emails_summary_recipient_by_default(monkeypatch):
    from shared import alerts
    from shared.config import settings

    monkeypatch.setattr(settings, "alert_send_to", None)
    smtp = MagicMock()
    with patch("smtplib.SMTP", return_value=smtp) as ctor:
        assert alerts.send_alert("scoring failed", "details")

    server = smtp.__enter__.return_value
    _, to, raw = server.sendmail.call_args.args
    assert to == [settings.summary_send_to]
    import email
    from email.header import decode_header, make_header
    msg = email.message_from_string(raw)
    assert str(make_header(decode_header(msg["Subject"]))) == "⚠️ SummerMail: scoring failed"
    assert msg.get_payload(decode=True) == b"details"
    assert ctor.call_args.kwargs["timeout"] == settings.smtp_timeout


def test_send_alert_swallows_smtp_errors():
    from shared import alerts

    with patch("smtplib.SMTP", side_effect=OSError("network down")):
        assert alerts.send_alert("x", "y") is False


def test_alerts_can_be_disabled(monkeypatch):
    from shared import alerts
    from shared.config import settings

    monkeypatch.setattr(settings, "alerts_enabled", False)
    with patch("smtplib.SMTP") as smtp:
        assert alerts.send_alert("x", "y") is False
    smtp.assert_not_called()
