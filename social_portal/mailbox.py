"""Reading replies from a mailbox over IMAP (outgoing connection only, like SMTP)."""

from __future__ import annotations

import imaplib
import re
import ssl
from dataclasses import dataclass

from .settings import Settings

IMAP_HOSTS = {  # SMTP server -> IMAP server of the same provider
    "smtp.gmail.com": "imap.gmail.com",
    "smtp.fastmail.com": "imap.fastmail.com",
    "smtp.mail.me.com": "imap.mail.me.com",
    "smtp-mail.outlook.com": "outlook.office365.com",
    "smtp.office365.com": "outlook.office365.com",
    "smtp.mail.yahoo.com": "imap.mail.yahoo.com",
    "smtp.protonmail.ch": "",       # Proton needs Bridge for IMAP
    "smtp-relay.brevo.com": "",     # sending only - no mailbox
}


class MailboxError(Exception):
    pass


def guess_imap_host(smtp_host: str) -> str:
    host = (smtp_host or "").strip().lower()
    if host in IMAP_HOSTS:
        return IMAP_HOSTS[host]
    if host.startswith("smtp."):
        return "imap." + host[5:]
    return ""


@dataclass
class ImapSettings:
    host: str
    port: int
    security: str
    user: str
    password: str
    folder: str

    @classmethod
    def from_settings(cls, s: Settings) -> ImapSettings:
        return cls(host=s.get("imap_host") or guess_imap_host(s.get("smtp_host")), port=s.get("imap_port"),
                   security=s.get("imap_security"), user=s.get("imap_user") or s.get("smtp_user"),
                   password=s.get("imap_password") or s.get("smtp_password"), folder=s.get("imap_folder") or "INBOX")

    @property
    def configured(self) -> bool:
        return bool(self.host and self.user and self.password)


def _connect(cfg: ImapSettings, timeout: float = 30) -> imaplib.IMAP4:
    if not cfg.configured:
        raise MailboxError("the mailbox isn't set up - fill in 'Answer by email' in Settings > Email")
    context = ssl.create_default_context()
    try:
        if cfg.security == "ssl":
            conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(cfg.host, cfg.port, ssl_context=context, timeout=timeout)
        else:
            conn = imaplib.IMAP4(cfg.host, cfg.port, timeout=timeout)
            conn.starttls(ssl_context=context)
        conn.login(cfg.user, cfg.password)
        typ, _ = conn.select(_quote(cfg.folder))
        if typ != "OK":
            raise MailboxError(f"folder '{cfg.folder}' doesn't exist in the mailbox")
        return conn
    except imaplib.IMAP4.error as exc:
        raise MailboxError(f"IMAP: {_text(exc)}") from exc
    except (OSError, ssl.SSLError) as exc:
        raise MailboxError(f"couldn't connect to {cfg.host}:{cfg.port}: {exc}") from exc


def _quote(folder: str) -> str:
    return folder if re.fullmatch(r"[A-Za-z0-9_./-]+", folder) else '"' + folder.replace('"', '\\"') + '"'


def _text(exc: Exception) -> str:
    raw = exc.args[0] if exc.args else exc
    return raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)


def _close(conn: imaplib.IMAP4) -> None:
    try:
        conn.logout()
    except Exception:  # noqa: BLE001
        pass


def _uids(data) -> list[int]:
    raw = data[0] if data and data[0] else b""
    return sorted(int(x) for x in raw.split())


def fetch_new(cfg: ImapSettings, last_uid: int, uidvalidity: int, limit: int = 50):
    """New messages since last_uid: (messages [(uid, raw bytes)], uidvalidity, newest uid).

    The first time (or when the server renumbered the folder) nothing is returned: the newest
    UID becomes the starting point, so older mail is never treated as a reply. Blocking."""
    conn = _connect(cfg)
    try:
        typ, data = conn.response("UIDVALIDITY")
        validity = int(data[0]) if data and data[0] else 0
        if validity != uidvalidity:
            _, data = conn.uid("search", None, "ALL")
            return [], validity, max(_uids(data), default=0)
        _, data = conn.uid("search", None, f"UID {last_uid + 1}:*")
        uids = [u for u in _uids(data) if u > last_uid][:limit]
        messages = []
        for uid in uids:
            typ, parts = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((p[1] for p in parts or [] if isinstance(p, tuple) and len(p) > 1), None)
            if typ == "OK" and raw:
                messages.append((uid, raw))
        return messages, validity, max(uids, default=last_uid)
    except imaplib.IMAP4.error as exc:
        raise MailboxError(f"IMAP: {_text(exc)}") from exc
    finally:
        _close(conn)


def mark_seen(cfg: ImapSettings, uids: list[int]) -> None:
    if not uids:
        return
    conn = _connect(cfg)
    try:
        conn.uid("store", ",".join(str(u) for u in uids), "+FLAGS", "(\\Seen)")
    except imaplib.IMAP4.error as exc:
        raise MailboxError(f"IMAP: {_text(exc)}") from exc
    finally:
        _close(conn)


def check(cfg: ImapSettings) -> int:
    """Log in and count the messages in the folder (for the Settings test button)."""
    conn = _connect(cfg)
    try:
        _, data = conn.uid("search", None, "ALL")
        return len(_uids(data))
    finally:
        _close(conn)
