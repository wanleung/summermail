"""Plain-text problem alerts sent by email through the configured SMTP account."""
import smtplib
from email.mime.text import MIMEText

from shared.config import settings


def send_alert(subject: str, body: str) -> bool:
    """Email an alert. Returns False (and logs) instead of raising if it cannot be sent.

    An alert is reported from code that is already handling a failure, so a
    second failure here must never mask or replace the first one.
    """
    to_addr = settings.alert_send_to or settings.summary_send_to
    print(f"ALERT: {subject}")
    if not settings.alerts_enabled:
        return False
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = f"⚠️ SummerMail: {subject}"
    msg["From"] = settings.gmail_user
    msg["To"] = to_addr
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout) as s:
            s.ehlo()
            s.starttls()
            s.login(settings.gmail_user, settings.gmail_app_password.get_secret_value())
            s.sendmail(settings.gmail_user, [to_addr], msg.as_string())
        return True
    except Exception as e:
        print(f"Could not send alert email: {type(e).__name__}: {e}")
        return False
