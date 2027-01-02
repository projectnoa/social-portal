import asyncio
from email.message import EmailMessage

import pytest

from conftest import ME, configure
from social_portal import digest, dm, mailbox, replies, threads
from social_portal.timeutil import now

ALICE = {"id": "9001", "username": "alice"}
SHOP = {"id": ME["user_id"], "username": ME["username"]}
GOOD_AUTH = ("mx.google.com; dkim=pass header.i=@example.com header.s=sel header.b=abc; "
             "spf=pass (google.com: domain of me@example.com designates 1.2.3.4 as permitted sender) "
             "smtp.mailfrom=me@example.com; dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=example.com")


def run(coro):
    return asyncio.run(coro)


def reply_email(token, body, sender="Me <me@example.com>", auth=GOOD_AUTH, message_id="<r1@example.com>",
                html=None, **headers):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "portal@gmail.com"
    msg["Subject"] = "Re: Instagram DM from @alice"
    msg["Message-ID"] = message_id
    if token:
        msg["In-Reply-To"] = f"<dm.{token}.aaaaaaaaaaaa@gmail.com>"
        msg["References"] = f"<dm.{token}@gmail.com> <dm.{token}.aaaaaaaaaaaa@gmail.com>"
    if auth:
        msg["Authentication-Results"] = auth
    for name, value in headers.items():
        msg[name.replace("_", "-")] = value
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


# --- reading replies ---------------------------------------------------------------------
@pytest.mark.parametrize("body, expected", [
    ("Sure, see you Saturday!\n\nOn Wed, Dec 31, 2026 at 10:15 AM Social portal <\nportal@gmail.com> wrote:\n\n"
     "> ##- Reply above this line to answer on Instagram -##\n> Reply to this email...\n", "Sure, see you Saturday!"),
    ("¡Claro! Nos vemos el sábado.\n\nEl mié, 31 dic 2026 a las 10:15, Social portal (<portal@gmail.com>) escribió:\n"
     "> ##- Reply above this line\n", "¡Claro! Nos vemos el sábado."),
    ("Yes!\n\nSent from my iPhone\n\n> On 31 Dec 2026, at 10:15, Social portal <p@gmail.com> wrote:\n>\n> hi\n",
     "Yes!"),
    ("Thanks a lot\n\n________________________________\nFrom: Social portal <p@gmail.com>\nSent: Wednesday\n",
     "Thanks a lot"),
    ("First line.\n\nSecond paragraph.\n\n-- \nJuan Reyes\nPhotographer\n", "First line.\n\nSecond paragraph."),
    ("Hello there\n##- Reply above this line to answer on Instagram -##\nold stuff", "Hello there"),
    ("Price is $40.\nref: dm.0123456789abcdef\n", "Price is $40."),
])
def test_strip_quoted(body, expected):
    assert replies.strip_quoted(body) == expected


@pytest.mark.parametrize("body, expected", [
    ("Yes, still available!\n#end\nJuan Reyes\nJuan Reyes Photography | www.example.com\n+1 555 0100\n",
     "Yes, still available!"),
    ("See you Saturday #end\nJuan\n", "See you Saturday"),
    ("Sure thing.\n\n#END\n\nBest,\nJuan\n\nOn Wed ... wrote:\n> hi\n", "Sure thing."),
    ("Line one\nLine two\n  #end  \nsig", "Line one\nLine two"),
    ("#seen\n#end\nJuan Reyes Photography", "#seen"),
    ("This is #endless fun, #ending soon\n-- \nJuan", "This is #endless fun, #ending soon"),
    ("Only the quote has it\n\n> #end\n> old", "Only the quote has it"),
])
def test_end_marker_cuts_the_signature(body, expected):
    assert replies.strip_quoted(body) == expected


def test_end_marker_in_an_html_reply():
    html = ('<div>Thanks! Shipping Monday.</div><div>#end</div><div><b>Juan Reyes</b><br>'
            '<a href="https://example.com">example.com</a></div><div class="gmail_quote">On ... wrote:</div>')
    assert replies.strip_quoted(replies.html_to_text(html)) == "Thanks! Shipping Monday."


def test_html_only_reply_skips_the_quote():
    html = ('<div dir="ltr">Great, <b>thanks</b>!<br>See you</div><br><div class="gmail_quote">'
            '<div>On Wed ... wrote:</div><blockquote>##- Reply above this line</blockquote></div>')
    assert replies.strip_quoted(replies.html_to_text(html)) == "Great, thanks!\nSee you"


def test_sender_verification():
    def msg(*auth):
        m = EmailMessage()
        for a in auth:
            m["Authentication-Results"] = a
        return m
    assert replies.verify_sender(msg(GOOD_AUTH), "me@example.com")[0]
    assert replies.verify_sender(msg("mx.google.com; dkim=pass header.d=mail.example.com"), "me@example.com")[0]
    forged = msg("mx.google.com; dkim=pass header.d=evil.test; dmarc=fail")
    assert not replies.verify_sender(forged, "me@example.com")[0]
    assert not replies.verify_sender(msg(), "me@example.com")[0]
    # a forged result lower down doesn't count: only the receiving server's (topmost) header does
    assert not replies.verify_sender(msg("mx.google.com; dmarc=fail header.from=example.com", GOOD_AUTH),
                                     "me@example.com")[0]


def test_automatic_messages_are_recognised():
    from email import message_from_bytes, policy

    def parsed(**h):
        return message_from_bytes(reply_email("0" * 16, "x", **h), policy=policy.default)
    assert replies.is_automatic(parsed(Auto_Submitted="auto-replied"))
    assert replies.is_automatic(parsed(X_Social_Portal="0.3.0"))
    assert replies.is_automatic(parsed(Precedence="bulk"))
    assert not replies.is_automatic(parsed())


# --- the whole flow ---------------------------------------------------------------------------
@pytest.fixture
def chat(portal, graph):
    """A conversation with Alice waiting for a reply, and answering by email switched on."""
    configure(portal)
    portal.settings.update({"replies_enabled": True, "mail_to": "Me <me@example.com>",
                            "mail_from": "Social portal <portal@gmail.com>", "smtp_user": "portal@gmail.com"})
    graph.add_message("c_1", "m_1", ALICE, SHOP, "Is the print still available?", now() - 600)
    run(dm.poll(portal))
    return threads.ensure_token(portal.db, "c_1")


def test_reply_by_email_is_sent_to_instagram(portal, graph, smtp, chat):
    outcome = run(replies.handle_message(portal, reply_email(
        chat, "Yes it is! I can ship Monday.\n\nOn Wed, Dec 31 Social portal wrote:\n> ##- Reply above this line\n")))
    assert outcome == "sent"
    assert graph.sent[0] == {"recipient": {"id": "9001"}, "message": {"text": "Yes it is! I can ship Monday."}}
    assert portal.db.scalar("SELECT source FROM messages WHERE direction = 'out'") == "email"
    confirmation = smtp.sent[-1]
    assert confirmation["subject"] == "Re: Instagram DM from @alice"
    assert "Sent to @alice on Instagram." in confirmation["text"]
    assert f"dm.{chat}" in confirmation["headers"]["References"]
    assert confirmation["headers"]["Reply-To"] == "portal@gmail.com"
    # the same email seen again (e.g. after a restart) does nothing
    assert run(replies.handle_message(portal, reply_email(chat, "Yes it is!"))) == "duplicate"
    assert len(graph.sent) == 1


def test_reply_with_end_marker_leaves_the_signature_out(portal, graph, smtp, chat):
    body = ("Yes it is! Pick-up Saturday 11-4.\n#end\nJuan Reyes\nJuan Reyes Photography\nwww.example.com\n\n"
            "On Wed, Dec 31 Social portal wrote:\n> ##- Reply above this line\n")
    assert run(replies.handle_message(portal, reply_email(chat, body))) == "sent"
    assert graph.sent[0]["message"]["text"] == "Yes it is! Pick-up Saturday 11-4."


def test_dm_email_explains_end_marker(portal, graph, smtp, chat):
    graph.add_message("c_1", "m_2", ALICE, SHOP, "Hello?", now() - 30)
    run(dm.poll(portal))
    run(dm.send_new_message_emails(portal))
    mail = smtp.sent[-1]
    assert "#end" in mail["text"] and "<strong>#end</strong>" in mail["html"]


def test_token_in_the_quoted_body_is_enough(portal, graph, chat):
    body = f"Sounds good\n\n> ##- Reply above this line\n> ref: dm.{chat}\n"
    assert run(replies.handle_message(portal, reply_email(None, body))) == "sent"
    assert graph.sent[0]["message"]["text"] == "Sounds good"


def test_unknown_sender_is_ignored_quietly(portal, graph, smtp, chat):
    outcome = run(replies.handle_message(portal, reply_email(chat, "send money", sender="x@evil.test")))
    assert outcome == "rejected" and graph.sent == [] and smtp.sent == []
    assert portal.db.scalar("SELECT status FROM email_replies") == "rejected"


def test_unverified_sender_is_not_sent(portal, graph, smtp, chat):
    outcome = run(replies.handle_message(portal, reply_email(chat, "hi", auth="mx.google.com; dmarc=fail")))
    assert outcome == "rejected" and graph.sent == []
    assert "an email reply wasn't sent" in smtp.sent[-1]["subject"]
    portal.settings.set("reply_require_auth", False)
    assert run(replies.handle_message(portal, reply_email(chat, "hi", auth=None, message_id="<r2@x>"))) == "sent"


def test_automatic_and_unrelated_mail_is_left_alone(portal, graph, chat):
    assert run(replies.handle_message(portal, reply_email(chat, "I'm on holiday", Auto_Submitted="auto-replied"))) \
        == "ignored"
    assert run(replies.handle_message(portal, reply_email(None, "newsletter", message_id="<n@x>"))) == "ignored"
    assert run(replies.handle_message(portal, reply_email("f" * 16, "unknown token", message_id="<u@x>"))) == "ignored"
    assert graph.sent == [] and portal.db.scalar("SELECT COUNT(*) FROM email_replies") == 0


def test_seen_command(portal, graph, smtp, chat):
    assert run(replies.handle_message(portal, reply_email(chat, "#seen\n\n> quoted"))) == "dismissed"
    conv = portal.db.one("SELECT * FROM conversations WHERE id = 'c_1'")
    assert dm.is_dismissed(conv) and not dm.needs_reply(conv) and graph.sent == []
    assert "Marked the conversation with @alice as seen" in smtp.sent[-1]["text"]


def test_failures_are_reported_by_email(portal, graph, smtp, chat):
    portal.settings.set("reply_confirm", False)
    portal.db.execute("UPDATE conversations SET last_inbound_at = ? WHERE id = 'c_1'", (now() - 30 * 3600,))
    assert run(replies.handle_message(portal, reply_email(chat, "late answer"))) == "failed"
    assert "Not sent." in smtp.sent[-1]["text"] and "24 hours" in smtp.sent[-1]["text"]
    assert run(replies.handle_message(portal, reply_email(chat, "x " * 3000, message_id="<long@x>"))) == "failed"
    assert "limit for email replies" in smtp.sent[-1]["text"]
    assert run(replies.handle_message(portal, reply_email(chat, "\n> only a quote", message_id="<e@x>"))) == "failed"
    assert graph.sent == []


def test_confirmation_can_be_turned_off(portal, graph, smtp, chat):
    portal.settings.set("reply_confirm", False)
    before = len(smtp.sent)
    assert run(replies.handle_message(portal, reply_email(chat, "ok"))) == "sent"
    assert len(smtp.sent) == before


def test_new_message_email_invites_a_reply(portal, graph, smtp, chat):
    graph.add_message("c_1", "m_2", ALICE, SHOP, "And framed?", now())
    run(dm.poll(portal))
    run(dm.send_new_message_emails(portal))
    mail = smtp.sent[-1]
    assert mail["text"].startswith(threads.MARKER) and f"ref: dm.{chat}" in mail["text"]
    assert mail["headers"]["Reply-To"] == "portal@gmail.com"


# --- the mailbox loop ------------------------------------------------------------------------
def test_check_mailbox(portal, graph, smtp, chat, monkeypatch):
    inbox = {"validity": 7, "messages": [(41, b"old")], "seen": []}

    def fetch_new(cfg, last_uid, validity):
        if validity != inbox["validity"]:
            return [], inbox["validity"], max(u for u, _ in inbox["messages"])
        new = [(u, raw) for u, raw in inbox["messages"] if u > last_uid]
        return new, inbox["validity"], max([u for u, _ in new] or [last_uid])
    monkeypatch.setattr(mailbox, "fetch_new", fetch_new)
    monkeypatch.setattr(mailbox, "mark_seen", lambda cfg, uids: inbox["seen"].extend(uids))
    portal.settings.update({"smtp_password": "app-password"})

    assert run(replies.check_mailbox(portal)) == 0              # first run: start after the newest mail
    assert portal.settings.get("imap_last_uid") == 41 and portal.settings.get("imap_uidvalidity") == 7
    inbox["messages"] += [(42, reply_email(chat, "On my way")), (43, reply_email(None, "spam", message_id="<s@x>"))]
    assert run(replies.check_mailbox(portal)) == 1
    assert graph.sent[0]["message"]["text"] == "On my way"
    assert inbox["seen"] == [42]                                 # unrelated mail stays unread
    assert portal.settings.get("imap_last_uid") == 43 and portal.settings.get("imap_last_ok_at")


def test_mailbox_failures_alert_after_an_hour(portal, smtp, chat, monkeypatch):
    def broken(*a):
        raise mailbox.MailboxError("IMAP: [AUTHENTICATIONFAILED] Invalid credentials")
    monkeypatch.setattr(mailbox, "fetch_new", broken)
    portal.settings.update({"smtp_password": "app-password"})
    run(replies.check_mailbox(portal))
    assert portal.settings.get("imap_failing_since") and not smtp.sent
    portal.settings.set("imap_failing_since", now() - 4000)
    run(replies.check_mailbox(portal))
    assert any("email replies aren't being read" in m["subject"] for m in smtp.sent)


# --- marking as seen -----------------------------------------------------------------------
def test_seen_hides_until_they_write_again(portal, graph, smtp, chat):
    dm.dismiss(portal, "c_1")
    conv = portal.db.one("SELECT * FROM conversations WHERE id = 'c_1'")
    assert not dm.needs_reply(conv) and conv["unread"] == 0
    assert digest.gather(portal, now() - 86400, now())["unanswered"] == []
    portal.db.execute("UPDATE conversations SET last_inbound_at = ? WHERE id = 'c_1'", (now() - 21 * 3600,))
    portal.db.execute("UPDATE conversations SET dismissed_for = last_inbound_at WHERE id = 'c_1'")
    assert run(dm.send_reminders(portal)) == 0                   # no reminder for a seen conversation
    graph.add_message("c_1", "m_9", ALICE, SHOP, "Hello again?", now())
    run(dm.poll(portal))
    assert dm.needs_reply(portal.db.one("SELECT * FROM conversations WHERE id = 'c_1'"))


# --- IMAP client against a fake server ---------------------------------------------------------
class FakeIMAP:
    mails = {5: b"Subject: a\r\n\r\nold", 6: b"Subject: b\r\n\r\nnew", 7: b"Subject: c\r\n\r\nnewer"}
    stored: list = []

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.host = host

    def login(self, user, password):
        if password != "app-password":
            import imaplib
            raise imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)")

    def select(self, folder):
        return ("OK", [b"3"]) if folder == "INBOX" else ("NO", [b"unknown folder"])

    def response(self, name):
        return name, [b"99"]

    def uid(self, command, *args):
        if command == "search":
            criteria = args[-1]
            low = int(criteria.split()[1].split(":")[0]) if criteria.startswith("UID") else 0
            found = [u for u in self.mails if u >= low] or [max(self.mails)]  # servers return the last for N:*
            return "OK", [" ".join(map(str, found)).encode()]
        if command == "fetch":
            uid = int(args[0])
            return "OK", [(f"{uid} (UID {uid} BODY[] {{10}}".encode(), self.mails[uid]), b")"]
        if command == "store":
            FakeIMAP.stored.append(args)
            return "OK", []

    def logout(self):
        pass


def test_imap_client(monkeypatch):
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", FakeIMAP)
    cfg = mailbox.ImapSettings("imap.gmail.com", 993, "ssl", "portal@gmail.com", "app-password", "INBOX")
    assert mailbox.fetch_new(cfg, 0, 0) == ([], 99, 7)           # baseline
    messages, validity, newest = mailbox.fetch_new(cfg, 5, 99)
    assert [u for u, _ in messages] == [6, 7] and newest == 7 and messages[0][1].endswith(b"new")
    assert mailbox.fetch_new(cfg, 7, 99) == ([], 99, 7)          # nothing new
    mailbox.mark_seen(cfg, [6, 7])
    assert FakeIMAP.stored[-1] == ("6,7", "+FLAGS", "(\\Seen)")
    assert mailbox.check(cfg) == 3
    with pytest.raises(mailbox.MailboxError, match="Invalid credentials"):
        mailbox.fetch_new(mailbox.ImapSettings("imap.gmail.com", 993, "ssl", "u", "wrong", "INBOX"), 0, 0)
    with pytest.raises(mailbox.MailboxError, match="doesn't exist"):
        mailbox.check(mailbox.ImapSettings("imap.gmail.com", 993, "ssl", "u", "app-password", "Nope"))


def test_imap_host_guess():
    assert mailbox.guess_imap_host("smtp.gmail.com") == "imap.gmail.com"
    assert mailbox.guess_imap_host("smtp.example.org") == "imap.example.org"
    assert mailbox.guess_imap_host("smtp-relay.brevo.com") == ""
