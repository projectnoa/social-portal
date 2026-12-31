import asyncio
from datetime import datetime

from conftest import configure
from social_portal import digest, workers
from social_portal.timeutil import now, zone

MADRID = zone("Europe/Madrid")


def ts(*args):
    return int(datetime(*args, tzinfo=MADRID).timestamp())


def test_daily_and_weekly_slots():
    at = ts(2027, 1, 13, 10, 30)  # a Wednesday
    assert digest.latest_slot("daily", 0, 1, 9, at, MADRID) == ts(2027, 1, 13, 9)
    assert digest.latest_slot("daily", 0, 1, 11, at, MADRID) == ts(2027, 1, 12, 11)
    assert digest.next_slot("daily", 0, 1, 11, at, 0, MADRID) == ts(2027, 1, 13, 11)
    # weekly on Monday 09:00
    assert digest.latest_slot("weekly", 0, 1, 9, at, MADRID) == ts(2027, 1, 11, 9)
    assert digest.next_slot("weekly", 0, 1, 9, at, 0, MADRID) == ts(2027, 1, 18, 9)
    # weekly on Wednesday 09:00, it's 10:30 Wednesday: the slot this morning
    assert digest.latest_slot("weekly", 2, 1, 9, at, MADRID) == ts(2027, 1, 13, 9)
    assert digest.latest_slot("off", 0, 1, 9, at, MADRID) is None


def test_monthly_and_dst():
    assert digest.latest_slot("monthly", 0, 1, 9, ts(2027, 1, 13, 10), MADRID) == ts(2027, 1, 1, 9)
    assert digest.latest_slot("monthly", 0, 15, 9, ts(2027, 1, 13, 10), MADRID) == ts(2026, 12, 15, 9)
    assert digest.next_slot("monthly", 0, 1, 9, ts(2027, 12, 2, 10), 0, MADRID) == ts(2028, 1, 1, 9)
    # clocks go forward on Sunday 28 March 2027; Monday 09:00 stays 09:00 local
    assert digest.next_slot("weekly", 0, 1, 9, ts(2027, 3, 27, 12), 0, MADRID) == ts(2027, 3, 29, 9)


def test_due_logic(portal):
    s = portal.settings
    s.update({"digest_frequency": "weekly", "digest_weekday": 0, "digest_hour": 9})
    monday_10 = ts(2027, 1, 11, 10)
    s.set("digest_last_sent_at", ts(2027, 1, 5, 12))
    assert digest.is_due(s, monday_10, MADRID)
    s.set("digest_last_sent_at", ts(2027, 1, 11, 9, 0, 30))
    assert not digest.is_due(s, monday_10, MADRID)
    s.update({"digest_frequency": "biweekly", "digest_last_sent_at": ts(2027, 1, 4, 9)})
    assert not digest.is_due(s, monday_10, MADRID)           # only one week since the last one
    assert digest.is_due(s, ts(2027, 1, 18, 9, 5), MADRID)
    assert digest.next_due(s, MADRID, monday_10) == ts(2027, 1, 18, 9)


def test_summary_email(portal, graph, smtp):
    configure(portal)
    t = now()
    db = portal.db
    db.execute("INSERT INTO conversations (id, peer_id, peer_username, last_inbound_at, last_message_at, last_snippet) "
               "VALUES ('c_1', '9', 'alice', ?, ?, 'Do you ship?')", (t - 3600, t - 3600))
    db.execute("INSERT INTO messages (id, conversation_id, direction, text, created_at, detected_at) "
               "VALUES ('m_1', 'c_1', 'in', 'Do you ship?', ?, ?)", (t - 3600, t - 3600))
    db.execute("INSERT INTO posts (kind, caption, status, created_at, updated_at, published_at, permalink) "
               "VALUES ('image', 'x', 'published', ?, ?, ?, 'https://www.instagram.com/p/abc/')", (t, t, t - 100))
    db.execute("INSERT INTO posts (kind, caption, status, created_at, updated_at, last_error) "
               "VALUES ('reel', 'y', 'failed', ?, ?, 'video too short')", (t, t))
    db.execute("INSERT INTO stats VALUES ('2000-01-01', 1200, 50, 70)")
    db.execute("INSERT INTO stats VALUES ('2099-01-01', 1234, 50, 77)")
    portal.settings.set("digest_last_sent_at", t - 7 * 86400)
    data = asyncio.run(digest.send(portal))
    assert data["messages_in"] == 1 and data["new_people"] == 1 and len(data["unanswered"]) == 1
    mail = smtp.sent[-1]
    assert "(1 waiting for a reply)" in mail["subject"]
    assert "@alice" in mail["text"] and "video too short" in mail["text"]
    assert "1234 followers (+34)" in mail["text"]
    assert "https://www.instagram.com/p/abc/" in mail["html"]
    assert portal.settings.get("digest_last_sent_at") >= t


def test_manual_summary_keeps_schedule(portal, smtp):
    configure(portal)
    portal.settings.set("digest_last_sent_at", 1000)
    asyncio.run(digest.send(portal, manual=True))
    assert portal.settings.get("digest_last_sent_at") == 1000 and "sent on request" in smtp.sent[-1]["text"]


def test_token_refresh_schedule(portal, graph):
    configure(portal)
    s = portal.settings
    s.update({"ig_token_saved_at": now() - 3600, "ig_token_refreshed_at": 0})
    asyncio.run(workers.refresh_token_if_due(portal))
    assert s.get("ig_token_refreshed_at") == 0                # too new to refresh
    s.set("ig_token_saved_at", now() - 8 * 86400)
    asyncio.run(workers.refresh_token_if_due(portal))
    assert s.get("ig_token").startswith("IGAAtesttoken-refreshed")
    assert abs(s.get("ig_token_expires_at") - (now() + graph.refresh_expires_in)) < 5


def test_manual_renewal_keeps_timestamps_when_it_fails(portal, graph):
    configure(portal)
    s = portal.settings
    saved = now() - 3600
    s.update({"ig_token_saved_at": saved, "ig_token_refreshed_at": 0})
    graph.fail_next["GET refresh"] = {"message": "token too new", "code": 1}
    assert asyncio.run(workers.refresh_token_if_due(portal, force=True)) is False
    assert s.get("ig_token_saved_at") == saved and s.get("ig_token_status") == "ok"
    assert asyncio.run(workers.refresh_token_if_due(portal, force=True)) is True


def test_expired_token_is_reported_once(portal, graph, smtp):
    configure(portal)
    graph.valid_tokens.clear()

    async def go():
        await workers.dm_job(portal)
        await workers.dm_job(portal)
    asyncio.run(go())
    assert portal.settings.get("ig_token_status") == "invalid"
    alerts = [m for m in smtp.sent if "token" in m["subject"]]
    assert len(alerts) == 1 and "Unified login" in alerts[0]["text"]


def test_failing_checks_alert_after_an_hour(portal, graph, smtp):
    configure(portal)
    graph.fail_next["GET @account/conversations"] = {"message": "Service unavailable", "code": 2, "status": 503}
    asyncio.run(workers.dm_job(portal))
    assert portal.settings.get("dm_failing_since") and not smtp.sent
    portal.settings.set("dm_failing_since", now() - 4000)
    graph.fail_next["GET @account/conversations"] = {"message": "Service unavailable", "code": 2, "status": 503}
    asyncio.run(workers.dm_job(portal))
    assert any("aren't being checked" in m["subject"] for m in smtp.sent)
    asyncio.run(workers.dm_job(portal))  # works again
    assert portal.settings.get("dm_failing_since") == 0 and portal.settings.get("dm_last_error") == ""


def test_stats_snapshot(portal, graph):
    configure(portal)
    asyncio.run(workers.snapshot_stats(portal))
    assert portal.db.one("SELECT followers FROM stats")["followers"] == 1234
