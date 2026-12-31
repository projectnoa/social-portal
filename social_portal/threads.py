"""Ties emails to conversations: a secret token per conversation, carried in the Message-ID /
References headers and a "ref:" line in the body (see replies.py)."""

from __future__ import annotations

import re
import secrets
from email.utils import parseaddr

from .mailer import sender_domain

MARKER = "##- Reply above this line to answer on Instagram -##"
TOKEN_RE = re.compile(r"\bdm\.([0-9a-f]{16})\b")


def ensure_token(db, conversation_id: str) -> str:
    token = db.scalar("SELECT reply_token FROM conversations WHERE id = ?", (conversation_id,))
    if not token:
        token = secrets.token_hex(8)
        db.execute("UPDATE conversations SET reply_token = ? WHERE id = ?", (token, conversation_id))
    return token


def reply_address(settings) -> str:
    """Where replies should go: the mailbox the portal reads (its login if that's an address)."""
    user = settings.get("imap_user") or settings.get("smtp_user")
    if "@" in (user or ""):
        return user
    _, addr = parseaddr(settings.get("mail_from"))
    return addr


def thread_headers(portal, conversation_id: str) -> dict[str, str]:
    token = ensure_token(portal.db, conversation_id)
    domain = sender_domain(portal.settings.get("mail_from")) or "social-portal.local"
    root = f"<dm.{token}@{domain}>"
    headers = {"Message-ID": f"<dm.{token}.{secrets.token_hex(6)}@{domain}>", "In-Reply-To": root,
               "References": root}
    if portal.settings.get("replies_enabled") and reply_address(portal.settings):
        headers["Reply-To"] = reply_address(portal.settings)
    return headers


def email_context(portal, conversation_id: str) -> dict:
    """Template values for an email about a conversation."""
    return {"token": ensure_token(portal.db, conversation_id), "marker": MARKER,
            "replies_enabled": bool(portal.settings.get("replies_enabled"))}
