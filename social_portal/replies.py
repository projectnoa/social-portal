"""Answering Instagram messages by replying to the portal's emails.

Each conversation gets a secret reply token. Emails about a conversation carry it in their
Message-ID/References headers (so mail apps thread them, and replies point back to it) and in
a "ref:" line in the body (in case a mail app drops the headers). The portal reads new mail
from its own mailbox over IMAP - an outgoing connection, nothing on the internet connects in -
and turns a reply into an Instagram message when all of these hold:

  * it points to a conversation's token,
  * it comes from one of the addresses the portal emails (Settings > Email > Send to),
  * the receiving mail server verified that sender (DMARC or aligned DKIM pass) - can be turned off,
  * it isn't an automatic message (out-of-office, bounce, the portal's own mail).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

from . import dm, mailbox
from .core import NotConnected
from .mailer import MailError
from .threads import MARKER, TOKEN_RE, thread_headers
from .timeutil import now

log = logging.getLogger("social_portal")

MARKER_RE = re.compile(r"^[>\s]*#+-?\s*Reply above this line", re.IGNORECASE)
SEEN_COMMANDS = {"#seen", "/seen", "#visto", "/visto"}
# "#end" (on its own line or at the end of your text): nothing from there down is sent - put it
# above your signature. Not matched inside words or longer tags (#endless, #ending).
END_RE = re.compile(r"(?<![\w#])#end(?![\w-])", re.IGNORECASE)
MAX_PARTS = 5          # longest reply accepted, in Instagram messages of 1000 bytes
FAILING_ALERT_AFTER = 3600

# "On Wed, 31 Dec 2026 at 10:15, Social portal <x@y> wrote:" in a few languages
ATTRIBUTION_END = re.compile(
    r"(wrote|escribió|escribio|a écrit|schrieb|ha scritto|scrisse|escreveu|schreef|skrev|kirjoitti|napisał)\s*:\s*$",
    re.IGNORECASE)
ATTRIBUTION_START = re.compile(r"^(On|El|Le|Am|Il|Em|Op|Den|Dne|W dniu)\s", re.IGNORECASE)
CUT_LINES = (
    re.compile(r"^-{2,}\s*(Original Message|Mensaje original|Message d'origine|Ursprüngliche Nachricht)", re.I),
    re.compile(r"^_{10,}\s*$"),                       # Outlook separator
    re.compile(r"^(From|De|Von|Da):\s.+", re.I),      # Outlook-style quoted header block
)
SIGNATURE_LINES = re.compile(
    r"^(Sent from my |Enviado desde mi |Envoyé de mon |Von meinem .* gesendet|Get Outlook for |"
    r"Obtener Outlook para )", re.IGNORECASE)


# --- reading a reply --------------------------------------------------------------------
def find_token(msg: EmailMessage) -> str | None:
    for header in ("In-Reply-To", "References"):
        match = TOKEN_RE.search(str(msg.get(header) or ""))
        if match:
            return match.group(1)
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html") and not part.is_attachment():
            try:
                match = TOKEN_RE.search(part.get_content())
            except (LookupError, ValueError):
                continue
            if match:
                return match.group(1)
    return None


def is_automatic(msg: EmailMessage) -> str | None:
    """A reason if this is an automatic message we must never act on."""
    if msg.get("X-Social-Portal"):
        return "sent by the portal itself"
    auto = str(msg.get("Auto-Submitted") or "no").strip().lower()
    if auto != "no":
        return f"automatic message (Auto-Submitted: {auto})"
    if msg.get("X-Autoreply") or msg.get("X-Autorespond") or msg.get("X-Auto-Response-Suppress", "").lower() == "all":
        return "automatic reply"
    if str(msg.get("Precedence") or "").strip().lower() in ("bulk", "junk", "list", "auto_reply"):
        return "bulk or automatic message"
    if msg.get_content_type() == "multipart/report":
        return "delivery report"
    return None


def verify_sender(msg: EmailMessage, sender: str) -> tuple[bool, str]:
    """Trust the receiving server's verdict (the topmost Authentication-Results header)."""
    results = msg.get_all("Authentication-Results") or []
    if not results:
        return False, "the receiving mail server added no Authentication-Results"
    top = " ".join(str(results[0]).split())
    domain = sender.rsplit("@", 1)[-1].lower()

    def aligned(other: str) -> bool:
        other = other.lower().lstrip("@").rsplit("@", 1)[-1]
        return bool(other) and (other == domain or domain.endswith("." + other) or other.endswith("." + domain))

    for clause in top.split(";"):
        clause = clause.strip()
        if re.match(r"dmarc=pass\b", clause, re.I):
            header_from = re.search(r"header\.from=([^\s;]+)", clause, re.I)
            if not header_from or aligned(header_from.group(1)):
                return True, "DMARC pass"
        if re.match(r"dkim=pass\b", clause, re.I):
            signer = re.search(r"header\.(?:d|i)=([^\s;]+)", clause, re.I)
            if signer and aligned(signer.group(1)):
                return True, "DKIM pass"
    return False, f"the receiving server didn't verify {domain} ({top[:160]})"


class _HTMLText(HTMLParser):
    """Visible text of an HTML email, without quoted parts (blockquote, Gmail's gmail_quote)."""

    BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.stack: list[bool] = []

    def handle_starttag(self, tag, attrs):
        classes = dict(attrs).get("class") or ""
        quoted = tag == "blockquote" or "gmail_quote" in classes or "yahoo_quoted" in classes
        if tag in ("style", "script", "head", "title") or quoted:
            self.skip += 1
            self.stack.append(True)
        elif tag not in ("br", "img", "hr", "meta", "input"):
            self.stack.append(False)
        if tag in self.BLOCKS and not self.skip:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("br", "img", "hr", "meta", "input") or not self.stack:
            return
        if self.stack.pop():
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = _HTMLText()
    parser.feed(html)
    return "".join(parser.out)


def strip_quoted(text: str) -> str:
    """The new part of a reply: everything above #end, the quoted original and the signature."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        end = END_RE.search(line)
        if end and not stripped.startswith(">"):
            kept.append(line[: end.start()])
            break
        if MARKER_RE.match(line) or TOKEN_RE.search(line) and stripped.lower().startswith(("ref", "> ref")):
            break
        if stripped.startswith(">"):
            break
        if any(rx.match(stripped) for rx in CUT_LINES) and any(k.strip() for k in kept):
            break
        if stripped == "--" or line.rstrip("\n") == "-- ":
            break
        kept.append(line)
    # drop a trailing attribution line ("On ... wrote:"), which Gmail may wrap onto two lines
    while kept and not kept[-1].strip():
        kept.pop()
    if kept and ATTRIBUTION_END.search(kept[-1].strip()):
        last = kept.pop().strip()
        if not ATTRIBUTION_START.match(last) and kept and ATTRIBUTION_START.match(kept[-1].strip()):
            kept.pop()
    while kept and (not kept[-1].strip() or SIGNATURE_LINES.match(kept[-1].strip())):
        kept.pop()
    while kept and not kept[0].strip():
        kept.pop(0)
    return "\n".join(line.rstrip() for line in kept).strip()


def reply_text(msg: EmailMessage) -> str:
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is None:
        return ""
    try:
        content = body.get_content()
    except (LookupError, ValueError):
        return ""
    if body.get_content_type() == "text/html":
        content = html_to_text(content)
    return strip_quoted(content)


# --- processing -----------------------------------------------------------------------------
def _allowed_senders(settings) -> set[str]:
    return {addr.lower() for _, addr in getaddresses(settings.mail_recipients()) if addr}


def _record(db, message_id: str, sender: str, conversation_id: str | None, status: str, detail: str) -> None:
    db.execute("INSERT OR IGNORE INTO email_replies (message_id, received_at, sender, conversation_id, status, detail) "
               "VALUES (?, ?, ?, ?, ?, ?)", (message_id, now(), sender, conversation_id, status, detail[:1000]))


async def _tell(portal, conv, ok: bool, text: str, detail: str) -> None:
    """Confirmation (if wanted) or failure notice, in the same email thread as the conversation."""
    if ok and not portal.settings.get("reply_confirm"):
        return
    who = conv["peer_username"] or "someone"
    try:
        await portal.send_email(f"Re: Instagram DM from @{who}", "reply_result",
                                headers=thread_headers(portal, conv["id"]), ok=ok, text=text, detail=detail,
                                username_from=who, url=portal.link(f"/inbox/{conv['id']}"),
                                replies_enabled=True, marker=MARKER, token=conv["reply_token"] or "")
    except MailError:
        pass


async def handle_message(portal, raw: bytes) -> str:
    """Act on one email from the mailbox. Returns what happened (sent, failed, dismissed,
    rejected, duplicate, ignored)."""
    db, settings = portal.db, portal.settings
    msg = message_from_bytes(raw, policy=policy.default)
    message_id = str(msg.get("Message-ID") or "").strip() or "sha256:" + hashlib.sha256(raw).hexdigest()[:32]
    if db.one("SELECT 1 FROM email_replies WHERE message_id = ?", (message_id,)):
        return "duplicate"
    if is_automatic(msg):
        return "ignored"
    token = find_token(msg)
    conv = db.one("SELECT * FROM conversations WHERE reply_token = ?", (token,)) if token else None
    if conv is None:
        return "ignored"  # not a reply to the portal; leave it alone
    _, sender = parseaddr(str(msg.get("From") or ""))
    sender = sender.lower()
    who = conv["peer_username"] or "someone"

    if sender not in _allowed_senders(settings):
        _record(db, message_id, sender, conv["id"], "rejected", "sender isn't one of the portal's email recipients")
        portal.record("email", f"Ignored an email reply for @{who} from {sender or 'an unknown sender'}: "
                               "not one of the addresses in Settings > Email > Send to", "warn", f"/inbox/{conv['id']}")
        return "rejected"
    if settings.get("reply_require_auth"):
        ok, why = verify_sender(msg, sender)
        if not ok:
            _record(db, message_id, sender, conv["id"], "rejected", why)
            portal.record("email", f"Didn't send an email reply for @{who}: {why}", "warn", f"/inbox/{conv['id']}")
            await portal.alert("reply_unverified", "an email reply wasn't sent",
                               f"A reply to @{who} from {sender} arrived, but {why}, so it could have been forged "
                               "and wasn't sent to Instagram.\n\nIf it was you: your mail provider doesn't sign its "
                               "mail in a way the portal's mailbox can check. Reply from the portal instead, or turn "
                               "off 'Only accept verified replies' in Settings > Email.",
                               link=f"/inbox/{conv['id']}", cooldown_hours=6)
            return "rejected"

    text = reply_text(msg)
    if not text:
        _record(db, message_id, sender, conv["id"], "failed", "empty reply")
        await _tell(portal, conv, False, "", "The reply was empty (only quoted text?), so nothing was sent.")
        return "failed"
    if text.strip().lower() in SEEN_COMMANDS:
        dm.dismiss(portal, conv["id"], via="email")
        _record(db, message_id, sender, conv["id"], "dismissed", "")
        await _tell(portal, conv, True, "", f"Marked the conversation with @{who} as seen. It comes back when "
                                            "they write again.")
        return "dismissed"
    parts = len(dm.split_message(text))
    if parts > MAX_PARTS:
        _record(db, message_id, sender, conv["id"], "failed", f"too long ({parts} messages)")
        await _tell(portal, conv, False, text, f"The reply would take {parts} Instagram messages (each up to 1000 "
                                               f"bytes); the limit for email replies is {MAX_PARTS}. Shorten it.")
        return "failed"
    attachments = [p for p in msg.iter_attachments() if not p.get_content_type().startswith("text/")]
    try:
        sent = await dm.send_reply(portal, conv["id"], text, via="email")
    except (dm.ReplyError, NotConnected) as exc:
        _record(db, message_id, sender, conv["id"], "failed", str(exc))
        await _tell(portal, conv, False, text, str(exc)[:1].upper() + str(exc)[1:])
        return "failed"
    _record(db, message_id, sender, conv["id"], "sent", f"{sent} message(s)")
    note = " Attachments aren't sent - only the text." if attachments else ""
    await _tell(portal, conv, True, text, f"Sent to @{who} on Instagram"
                + (f" as {sent} messages." if sent > 1 else ".") + note)
    return "sent"


async def check_mailbox(portal) -> int:
    """Read new mail and act on replies. Returns how many replies were handled."""
    s = portal.settings
    if not s.get("replies_enabled"):
        return 0
    cfg = mailbox.ImapSettings.from_settings(s)
    if not cfg.configured:
        return 0
    try:
        messages, validity, newest = await asyncio.to_thread(
            mailbox.fetch_new, cfg, s.get("imap_last_uid"), s.get("imap_uidvalidity"))
    except mailbox.MailboxError as exc:
        await _failed(portal, str(exc))
        return 0
    if validity != s.get("imap_uidvalidity"):
        s.update({"imap_uidvalidity": validity, "imap_last_uid": newest})
        _ok(portal)
        return 0
    handled: list[int] = []
    for uid, raw in messages:
        try:
            outcome = await handle_message(portal, raw)
        except Exception:  # noqa: BLE001 - one odd email must not block the rest
            log.exception("couldn't process email uid %s", uid)
            outcome = "error"
        if outcome in ("sent", "failed", "dismissed", "rejected"):
            handled.append(uid)
        s.set("imap_last_uid", uid)
    if handled:
        try:
            await asyncio.to_thread(mailbox.mark_seen, cfg, handled)
        except mailbox.MailboxError as exc:
            log.warning("couldn't mark replies as read: %s", exc)
    _ok(portal)
    return len(handled)


def _ok(portal) -> None:
    s = portal.settings
    if s.get("imap_failing_since"):
        portal.record("email", "Reading email replies works again")
        portal.clear_alert("imap_failing")
    s.update({"imap_last_ok_at": now(), "imap_last_error": "", "imap_failing_since": 0})


async def _failed(portal, message: str) -> None:
    s = portal.settings
    t = now()
    if not s.get("imap_failing_since"):
        portal.record("email", f"Couldn't read the reply mailbox: {message}", "warn", "/settings#email")
    s.update({"imap_last_error": message, "imap_failing_since": s.get("imap_failing_since") or t})
    if t - s.get("imap_failing_since") >= FAILING_ALERT_AFTER:
        await portal.alert("imap_failing", "email replies aren't being read",
                           f"The portal can't read its mailbox, so replies you send by email aren't reaching "
                           f"Instagram.\n\nLast error: {message}", link="/settings#email", cooldown_hours=12)
