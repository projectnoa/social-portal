import asyncio

import pytest

from conftest import ME, configure
from social_portal import dm
from social_portal.timeutil import now

ALICE = {"id": "9001", "username": "alice"}
BOB = {"id": "9002", "username": "bob"}
SHOP = {"id": ME["user_id"], "username": ME["username"]}


def run(coro):
    return asyncio.run(coro)


def test_first_check_imports_without_emailing(portal, graph, smtp):
    configure(portal)
    t = now()
    graph.add_message("c_1", "m_1", ALICE, SHOP, "Hi! Do you ship to Canada?", t - 3600)
    graph.add_message("c_1", "m_2", SHOP, ALICE, "Yes we do", t - 3000)
    graph.add_message("c_2", "m_3", BOB, SHOP, "Love the new collection", t - 600)

    async def go():
        assert await dm.poll(portal) == 0
        assert await dm.send_new_message_emails(portal) == 0
    run(go())
    db = portal.db
    assert db.scalar("SELECT COUNT(*) FROM messages") == 3
    assert db.scalar("SELECT COUNT(*) FROM messages WHERE notified = 0") == 0
    c1 = db.one("SELECT * FROM conversations WHERE id = 'c_1'")
    assert c1["peer_username"] == "alice" and c1["peer_id"] == "9001"
    assert c1["last_outbound_at"] > c1["last_inbound_at"] and not dm.needs_reply(c1)
    c2 = db.one("SELECT * FROM conversations WHERE id = 'c_2'")
    assert dm.needs_reply(c2) and c2["unread"] == 0
    assert smtp.sent == []
    assert portal.settings.get("dm_initial_sync_done")


def test_new_messages_are_emailed_once(portal, graph, smtp):
    configure(portal)
    t = now()
    graph.add_message("c_1", "m_1", ALICE, SHOP, "Hi", t - 7200)

    async def go():
        await dm.poll(portal)
        graph.add_message("c_1", "m_2", ALICE, SHOP, "Are you open on Sunday?", t - 60)
        graph.add_message("c_2", "m_3", BOB, SHOP, "Collab?", t - 30,
                          attachments={"data": [{"image_data": {"url": "https://cdn.example/x.jpg"}}]})
        assert await dm.poll(portal) == 2
        assert await dm.send_new_message_emails(portal) == 2
        assert await dm.send_new_message_emails(portal) == 0   # nothing new
        assert await dm.poll(portal) == 0                       # nothing changed
    run(go())
    # one email per conversation, each in its own thread
    assert [m["subject"] for m in smtp.sent] == ["Instagram DM from @alice", "Instagram DM from @bob"]
    alice, bob = smtp.sent
    assert "Are you open on Sunday?" in alice["text"] and "https://10.0.0.50/inbox/c_1" in alice["text"]
    assert "[photo]" in bob["text"]
    assert alice["headers"]["References"] != bob["headers"]["References"]
    assert alice["headers"]["Auto-Submitted"] == "auto-generated" and "X-Social-Portal" in alice["headers"]
    assert portal.db.scalar("SELECT SUM(unread) FROM conversations") == 2


def test_email_content_modes_and_delay(portal, graph, smtp):
    configure(portal)
    portal.settings.update({"notify_content": "none", "notify_delay": 300})
    t = now()
    graph.add_message("c_1", "m_1", ALICE, SHOP, "old", t - 7200)

    async def go():
        await dm.poll(portal)
        graph.add_message("c_1", "m_2", ALICE, SHOP, "secret plans", t)
        await dm.poll(portal)
        assert await dm.send_new_message_emails(portal) == 0  # still gathering
        portal.db.execute("UPDATE messages SET detected_at = detected_at - 400")
        assert await dm.send_new_message_emails(portal) == 1
    run(go())
    assert "secret plans" not in smtp.sent[0]["text"]
    assert "open the portal to read it" in smtp.sent[0]["text"]
    assert smtp.sent[0]["subject"] == "Instagram DM from @alice"


def test_email_off_or_failing(portal, graph, smtp):
    configure(portal)
    t = now()
    graph.add_message("c_1", "m_1", ALICE, SHOP, "old", t - 7200)

    async def go():
        await dm.poll(portal)
        graph.add_message("c_1", "m_2", ALICE, SHOP, "new", t)
        await dm.poll(portal)
        smtp.fail = True
        assert await dm.send_new_message_emails(portal) == 0
        assert portal.db.scalar("SELECT COUNT(*) FROM messages WHERE notified = 0") == 1  # kept for a retry
        smtp.fail = False
        assert await dm.send_new_message_emails(portal) == 0  # backing off for 10 minutes
        portal.settings.set("email_last_error_at", now() - 700)
        assert await dm.send_new_message_emails(portal) == 1
    run(go())
    assert portal.settings.get("email_last_error") == ""


def test_reply_and_window(portal, graph):
    configure(portal)
    t = now()
    graph.add_message("c_1", "m_1", ALICE, SHOP, "Hi", t - 3600)

    async def go():
        await dm.poll(portal)
        sent = await dm.send_reply(portal, "c_1", "Hello Alice! " + "x" * 1500)
        assert sent == 2
        # the next check sees our reply under the same id and doesn't duplicate it
        graph.add_message("c_1", "m_sent_1", SHOP, ALICE, graph.sent[0]["message"]["text"], now())
        await dm.poll(portal)
    run(go())
    assert all(len(s["message"]["text"].encode()) <= 1000 for s in graph.sent)
    assert graph.sent[0]["recipient"]["id"] == "9001"
    assert "tag" not in graph.sent[0]
    assert portal.db.scalar("SELECT COUNT(*) FROM messages WHERE direction = 'out'") == 2
    assert not dm.needs_reply(portal.db.one("SELECT * FROM conversations WHERE id = 'c_1'"))


def test_reply_window_rules(portal, graph):
    configure(portal)
    t = now()
    graph.add_message("c_1", "m_1", ALICE, SHOP, "Hi", t - 30 * 3600)

    async def go():
        await dm.poll(portal)
        with pytest.raises(dm.ReplyError, match="24 hours"):
            await dm.send_reply(portal, "c_1", "sorry for the delay")
        portal.settings.set("human_agent", True)
        await dm.send_reply(portal, "c_1", "sorry for the delay")
    run(go())
    assert graph.sent[0]["tag"] == "HUMAN_AGENT" and graph.sent[0]["messaging_type"] == "MESSAGE_TAG"


def test_split_message():
    text = ("First paragraph. " * 40) + "\n\n" + ("Second one is here. " * 40)
    parts = dm.split_message(text)
    assert len(parts) >= 2 and all(len(p.encode()) <= 1000 for p in parts)
    assert dm.split_message("ñ" * 700)[0].encode().__len__() <= 1000
    assert "".join(dm.split_message("short")) == "short"


def test_reminder_before_window_closes(portal, graph, smtp):
    configure(portal)
    t = now()
    graph.add_message("c_1", "m_1", ALICE, SHOP, "older", t - 25 * 3600)

    async def go():
        await dm.poll(portal)
        graph.add_message("c_1", "m_2", ALICE, SHOP, "Hello??", t - 21 * 3600)  # window closes in 3 h
        await dm.poll(portal)
        await dm.send_new_message_emails(portal)
        assert await dm.send_reminders(portal) == 1
        assert await dm.send_reminders(portal) == 0  # once per message
    run(go())
    assert smtp.sent[-1]["subject"].startswith("Reply to @alice before")
    assert "Hello??" in smtp.sent[-1]["text"]


def test_older_api_versions_without_extra_fields(portal, graph):
    configure(portal)
    graph.reject_extended_fields = True
    graph.add_message("c_1", "m_1", ALICE, SHOP, "plain text only", now() - 60)
    run(dm.poll(portal))
    assert portal.db.scalar("SELECT text FROM messages WHERE id = 'm_1'") == "plain text only"


def test_story_and_share_attachments():
    msg = {"story": {"reply_to": {"link": "https://cdn/story.jpg", "id": "1"}},
           "shares": {"data": [{"link": "https://www.instagram.com/p/abc/"}]}}
    found = dm.extract_attachments(msg)
    assert {a["type"] for a in found} == {"story_reply", "share"}
    assert dm.snippet("", found) == "[shared post, replied to your story]"


def test_only_web_links_are_kept():
    msg = {"attachments": {"data": [{"image_data": {"url": "javascript:alert(1)"}}]},
           "shares": {"data": [{"link": "https://www.instagram.com/p/abc/"}]}}
    found = dm.extract_attachments(msg)
    assert found[0]["url"] is None and found[1]["url"].startswith("https://")
