import email
import email.errors
import email.header
import hashlib
import imaplib
import json
import re
import sqlite3
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from typing import Optional

from shared.config import settings
from shared.models import Email


def _message_id_hash(message_id: str) -> str:
    """Generate deterministic SHA-256 hash of a message ID."""
    return hashlib.sha256(message_id.encode()).hexdigest()


def _safe_decode(payload: bytes, charset: Optional[str]) -> str:
    """Decode bytes with the declared charset, falling back to UTF-8.

    Real mail declares charsets Python does not know ("unknown-8bit",
    "x-user-defined", typos); that must cost a few odd characters, not the run.
    """
    try:
        return payload.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _decode_header(value: str) -> str:
    """Decode email header value, handling MIME-encoded text."""
    if not value:
        return ""
    try:
        # make_header joins encoded-words the way RFC 2047 says to, without
        # inserting the spaces a naive join would
        return str(email.header.make_header(email.header.decode_header(value)))
    except (LookupError, UnicodeDecodeError, email.errors.HeaderParseError):
        parts = email.header.decode_header(value)
        return "".join(
            _safe_decode(p, cs) if isinstance(p, bytes) else p for p, cs in parts
        )


class _HTMLText(HTMLParser):
    """Collect the visible text of an HTML document."""

    _SKIP = {"script", "style", "head", "title"}
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skipping += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skipping:
            self._skipping -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skipping:
            self.parts.append(data)


def _html_to_text(html: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)
    text = "".join(parser.parts)
    lines = (re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _part_text(part: email.message.Message) -> str:
    payload = part.get_payload(decode=True)
    return _safe_decode(payload, part.get_content_charset()) if payload else ""


def _extract_body(msg: email.message.Message) -> str:
    """Extract the body as plain text.

    Prefers a text/plain part; HTML-only mail (most newsletters and
    notifications) falls back to the visible text of the text/html part.
    Attachments are never mistaken for the body.
    """
    html_part = None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            text = _part_text(part)
            if text.strip():
                return text
        elif ctype == "text/html" and html_part is None:
            html_part = part
    return _html_to_text(_part_text(html_part)) if html_part is not None else ""


_THRID_RE = re.compile(rb"X-GM-THRID (\d+)")
_LABELS_RE = re.compile(rb'X-GM-LABELS \(((?:[^()"]|"(?:[^"\\]|\\.)*")*)\)')
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")
_LABEL_TOKEN_RE = re.compile(rb'"((?:[^"\\]|\\.)*)"|(\S+)')


def _is_seen(meta: bytes) -> bool:
    flags = _FLAGS_RE.search(meta)
    return bool(flags) and b"\\Seen" in flags.group(1).split()


def _gmail_attrs(meta: bytes) -> tuple[str, list[str]]:
    """Pull Gmail's thread id and labels out of a FETCH response line.

    These are IMAP FETCH attributes (X-GM-THRID, X-GM-LABELS), not message
    headers, so they never appear in the parsed message itself.
    """
    thrid = _THRID_RE.search(meta)
    labels_m = _LABELS_RE.search(meta)
    labels = []
    if labels_m:
        for quoted, atom in _LABEL_TOKEN_RE.findall(labels_m.group(1)):
            raw = quoted.replace(b'\\"', b'"').replace(b"\\\\", b"\\") if quoted else atom
            labels.append(raw.decode("utf-8", errors="replace"))
    return (thrid.group(1).decode() if thrid else ""), labels


def _parse_email_message(
    msg: email.message.Message,
    is_read: bool = False,
    thread_id: str = "",
    labels: Optional[list[str]] = None,
) -> Email:
    """Parse email message into Email dataclass."""
    raw_from = msg.get("From", "")
    sender_name, sender_email = parseaddr(raw_from)
    sender_name = _decode_header(sender_name)

    raw_date = msg.get("Date", "")
    try:
        received_at = parsedate_to_datetime(raw_date).astimezone(timezone.utc)
    except Exception:
        received_at = datetime.now(timezone.utc)

    message_id = msg.get("Message-ID", "")
    if not message_id:
        stable = f"{sender_email}|{raw_date}|{msg.get('Subject', '')}"
        message_id = f"<generated-{hashlib.sha256(stable.encode()).hexdigest()}>"
    email_id = _message_id_hash(message_id)

    return Email(
        id=email_id,
        thread_id=thread_id,
        subject=_decode_header(msg.get("Subject", "(no subject)")),
        sender_email=sender_email.lower(),
        sender_name=sender_name,
        received_at=received_at,
        body_text=_extract_body(msg),
        labels=labels or [],
        is_read=is_read,
    )


def _insert_email(em: Email, conn: sqlite3.Connection) -> bool:
    """Insert email into database, skip silently if already exists. Returns True if inserted."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO emails (id, thread_id, subject, sender_email, sender_name, "
        "received_at, body_text, labels, is_read) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            em.id, em.thread_id, em.subject, em.sender_email, em.sender_name,
            em.received_at.isoformat(), em.body_text, json.dumps(em.labels), em.is_read,
        ),
    )
    conn.commit()
    return cursor.rowcount > 0


def _last_successful_run(conn: sqlite3.Connection) -> Optional[datetime]:
    """Return the start time of the last successful fetch, as UTC.

    The start, not the completion: mail that arrived while that run was in
    progress was not in its search results, so the next window must cover it.
    """
    row = conn.execute(
        "SELECT started_at FROM fetch_runs WHERE status='success' "
        "ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    if not row or not row["started_at"]:
        return None
    parsed = datetime.fromisoformat(row["started_at"])
    # SQLite datetime('now') is UTC but naive
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class IMAPClient:
    """IMAP client for fetching emails from Gmail."""

    def __init__(self):
        """Initialize IMAP client with Gmail credentials from settings."""
        self.host = "imap.gmail.com"
        self.user = settings.gmail_user
        self.password = settings.gmail_app_password.get_secret_value()

    def fetch_emails(self, scope: str, conn: sqlite3.Connection) -> int:
        """Fetch emails and store in DB. Returns count of new emails inserted."""
        mail = imaplib.IMAP4_SSL(self.host, timeout=settings.imap_timeout)
        try:
            mail.login(self.user, self.password)
            mail.select("INBOX")
            cutoff = self._window_start(scope, conn)
            _, data = mail.search(None, self._build_criteria(scope, cutoff))
            if not data or not data[0]:
                return 0

            ids = data[0].split()
            inserted = 0
            failed = 0
            for seq in ids:
                try:
                    if self._fetch_one(mail, seq, cutoff, conn):
                        inserted += 1
                except imaplib.IMAP4.abort:
                    raise  # connection is gone; nothing further can succeed
                except Exception as exc:
                    # One malformed message must not cost the rest of the inbox
                    failed += 1
                    print(f"Skipping message {seq!r}: {type(exc).__name__}: {exc}")
            if failed:
                print(f"Fetch finished with {failed} message(s) skipped")

            return inserted
        finally:
            mail.logout()

    def _fetch_one(self, mail, seq: bytes, cutoff: Optional[datetime], conn) -> bool:
        """Fetch, parse and store one message. Returns True if it was new."""
        # BODY.PEEK[] fetches the full message without marking it as read
        _, msg_data = mail.fetch(seq, "(X-GM-THRID X-GM-LABELS FLAGS BODY.PEEK[])")
        raw = None
        meta = b""
        for item in msg_data:
            if isinstance(item, tuple):
                meta += item[0] + b" "
                raw = raw or item[1]
            elif isinstance(item, bytes):
                meta += item + b" "  # attributes Gmail sends after the literal
        if raw is None:
            raise ValueError("no message body in FETCH response")

        thread_id, labels = _gmail_attrs(meta)
        msg = email.message_from_bytes(raw)
        em = _parse_email_message(
            msg, is_read=_is_seen(meta), thread_id=thread_id, labels=labels
        )
        # IMAP SINCE has date-only granularity, so it over-returns by up
        # to a day; trim to the window actually asked for.
        if cutoff and em.received_at < cutoff:
            return False
        return _insert_email(em, conn)

    def _window_start(self, scope: str, conn: sqlite3.Connection) -> Optional[datetime]:
        """Return the earliest received_at to accept, or None for no time bound."""
        if scope == "unread":
            return None
        if scope == "since_last_run":
            last = _last_successful_run(conn)
            if last:
                return last
        return datetime.now(timezone.utc) - timedelta(hours=24)

    def _build_criteria(self, scope: str, cutoff: Optional[datetime]) -> str:
        """Build IMAP search criteria for the given scope and window start."""
        if scope == "unread" or cutoff is None:
            return "UNSEEN"
        return f'SINCE "{cutoff.strftime("%d-%b-%Y")}"'
