"""Likes and comments: counts, new comments in the activity log, summaries and pages."""

from __future__ import annotations

import asyncio

import pytest
from conftest import FB_TOKEN, _iso, configure, jpeg_bytes
from fastapi.testclient import TestClient
from test_web import set_up

from social_portal import digest, engagement, workers
from test_web import csrf_of
from social_portal.timeutil import now
from social_portal.web.app import create_app

PIC = "https://scontent.cdninstagram.com/v/t51/{}.jpg"


def run(coro):
    return asyncio.run(coro)


def post(graph, media_id: str, caption: str, likes: int, comments: int, posted: int, kind: str = "IMAGE"):
    graph.own_media[media_id] = {"id": media_id, "caption": caption, "media_type": kind,
                                 "media_product_type": "FEED", "permalink": f"https://www.instagram.com/p/{media_id}/",
                                 "media_url": PIC.format(media_id), "timestamp": _iso(posted),
                                 "like_count": likes, "comments_count": comments}


def comment(cid: str, user: str, text: str, at: int, replies=()):
    item = {"id": cid, "username": user, "text": text, "timestamp": _iso(at), "like_count": 0}
    if replies:
        item["replies"] = {"data": list(replies)}
    return item


def activity(portal, kind: str) -> list[str]:
    return [r["message"] for r in portal.db.query("SELECT message FROM activity WHERE kind = ? ORDER BY id", (kind,))]


@pytest.fixture
def followed(portal, graph, cdn):
    configure(portal)
    t = now()
    post(graph, "1801", "Sunset over the bay #goldenhour", 120, 2, t - 5 * 86400)
    post(graph, "1802", "New menu is here", 40, 0, t - 2 * 86400)
    graph.comments["1801"] = [comment("c2", "bob", "Wow", t - 3000), comment("c1", "alice", "Gorgeous", t - 4000)]
    cdn.add(PIC.format("1801"), jpeg_bytes())
    cdn.add(PIC.format("1802"), jpeg_bytes())
    run(engagement.check(portal))
    return t


def test_first_check_is_quiet(portal, followed):
    assert portal.settings.get("engagement_started_at")
    assert portal.db.scalar("SELECT COUNT(*) FROM comments WHERE initial = 1") == 2
    assert activity(portal, "comments") == ["Started following likes and comments on your 2 newest posts"]
    assert activity(portal, "likes") == []
    assert portal.settings.get("engagement_comments") == "ok"
    assert engagement.thumb_file(portal, "1801") is not None          # a kept picture of the post


def test_new_comments_and_likes_are_logged(portal, graph, followed):
    t = now() + 5
    graph.own_media["1801"] |= {"comments_count": 5, "like_count": 135}
    graph.own_media["1802"] |= {"comments_count": 1, "like_count": 41}
    graph.comments["1801"] = [
        comment("c4", "myshop", "Thank you!", t + 2),                                   # our own reply
        comment("c3", "carol", "Where is this?", t + 1,
                replies=[{"id": "c3r", "username": "dave", "text": "Looks like Lisbon", "timestamp": _iso(t + 3)}]),
    ] + graph.comments["1801"]
    graph.comments["1802"] = [comment("c5", "erin", "Vegan options?", t)]
    portal.settings.set("engagement_likes_logged_at", 0)
    result = run(engagement.check(portal))
    assert result == {"likes": 16, "comments": 3}
    comments = activity(portal, "comments")[1:]
    assert sorted(comments) == ['@carol commented on "Sunset over the bay #goldenhour": Where is this?',
                                '@dave replied on "Sunset over the bay #goldenhour": Looks like Lisbon',
                                '@erin commented on "New menu is here": Vegan options?']
    likes = activity(portal, "likes")
    assert likes == ['16 new likes: +15 on "Sunset over the bay #goldenhour" (135), +1 on "New menu is here" (41)']
    # likes are added up: the next check within three hours logs nothing
    graph.own_media["1801"]["like_count"] = 140
    run(engagement.check(portal))
    assert len(activity(portal, "likes")) == 1
    assert portal.db.scalar("SELECT mine FROM comments WHERE id = 'c4'") == 1


def test_a_burst_of_comments_becomes_one_entry(portal, graph, followed):
    t = now() + 5
    graph.comments["1802"] = [comment(f"b{i}", f"fan{i}", "love it", t + i) for i in range(8)]
    graph.own_media["1802"]["comments_count"] = 8
    run(engagement.check(portal))
    entry = activity(portal, "comments")[-1]
    assert entry.startswith('8 new comments on "New menu is here": @fan0, @fan1')


def test_new_posts_count_all_their_likes(portal, graph, followed):
    post(graph, "1803", "Fresh post", 9, 0, now() + 60)
    portal.settings.set("engagement_likes_logged_at", 0)
    run(engagement.check(portal))
    assert activity(portal, "likes") == ['9 new likes: +9 on "Fresh post" (9)']


def test_many_comments_are_read_page_by_page(portal, graph, followed):
    t = now() + 5
    graph.comments["1802"] = [comment(f"p{i}", "fan", f"#{i}", t + i) for i in range(120)]
    graph.own_media["1802"]["comments_count"] = 120
    run(engagement.check(portal))
    assert portal.db.scalar("SELECT COUNT(*) FROM comments WHERE media_id = '1802'") == 120


def test_without_the_comments_permission_counts_still_work(portal, graph, cdn):
    configure(portal)
    graph.comments_forbidden = True
    t = now()
    post(graph, "1801", "Sunset", 10, 3, t - 86400)
    run(engagement.check(portal))
    assert portal.settings.get("engagement_comments") == "no_permission"
    warn = [m for m in activity(portal, "comments") if "instagram_manage_comments" in m]
    assert len(warn) == 1
    graph.own_media["1801"]["comments_count"] = 5
    run(engagement.check(portal))
    assert activity(portal, "comments")[-1] == '2 new comments on "Sunset" (5 in all)'
    calls = len([c for c in graph.calls if c[1].endswith("/comments")])
    graph.own_media["1801"]["comments_count"] = 6
    run(engagement.check(portal))                       # doesn't ask again for a day
    assert len([c for c in graph.calls if c[1].endswith("/comments")]) == calls
    # a new token may carry the permission: it's tried again right away
    graph.comments_forbidden = False
    graph.comments["1801"] = [comment("n1", "zoe", "hi", now() + 5)]
    graph.own_media["1801"]["comments_count"] = 7
    run(portal.connect_instagram(FB_TOKEN))
    run(engagement.check(portal))
    assert portal.settings.get("engagement_comments") == "ok"
    assert activity(portal, "comments")[-1] == '@zoe commented on "Sunset": hi'


def test_summary_adds_up_the_period(portal, graph, followed):
    db = portal.db
    start = now() - 7 * 86400
    # what the counts were before the period
    db.execute("INSERT INTO media_daily (media_id, day, like_count, comments_count) "
               "VALUES ('1801', '2000-01-01', 100, 1)")
    db.execute("UPDATE comments SET initial = 0, created_at = ? WHERE id = 'c2'", (now() - 3600,))
    data = engagement.summary(portal, start, now())
    assert data["likes"] == 20 + 40         # +20 on the old post, all 40 on the post made in the period
    assert data["comments"] == 1 and data["latest"][0]["username"] == "bob"
    assert data["posts"][0]["caption"] == "New menu is here" and data["posts"][0]["likes"] == 40


def test_summary_email_shows_likes_and_comments(portal, graph, smtp, followed):
    portal.settings.set("digest_last_sent_at", now() - 86400)
    portal.db.execute("UPDATE comments SET initial = 0, created_at = ? WHERE id = 'c2'", (now() - 60,))
    run(digest.send(portal, manual=True))
    mail = smtp.sent[-1]
    assert "Likes and comments" in mail["html"] and "new likes" in mail["html"]
    assert "@bob" in mail["html"] and "Wow" in mail["text"]
    assert "LIKES AND COMMENTS" in mail["text"]


def test_summary_without_tracking_has_no_section(portal, smtp):
    configure(portal)
    run(digest.send(portal, manual=True))
    assert "LIKES AND COMMENTS" not in smtp.sent[-1]["text"]


def test_worker_respects_the_setting_and_errors(portal, graph, followed):
    portal.settings.set("engagement_enabled", False)
    before = len(graph.calls)
    run(workers.engagement_job(portal))
    assert len(graph.calls) == before
    portal.settings.set("engagement_enabled", True)
    graph.fail_next["GET @account/media"] = {"message": "Service temporarily unavailable", "code": 2,
                                             "status": 503}
    run(workers.engagement_job(portal))
    assert "temporarily unavailable" in portal.settings.get("engagement_last_error")
    run(workers.engagement_job(portal))
    assert portal.settings.get("engagement_last_error") == ""


def test_pages(portal, graph, followed):
    t = now() + 5
    graph.comments["1801"] = [comment("c3", "carol", "Where is this?", t, replies=[
        {"id": "c3r", "username": "myshop", "text": "Lisbon!", "timestamp": _iso(t + 1)}])] + graph.comments["1801"]
    graph.own_media["1801"]["comments_count"] = 4
    run(engagement.check(portal))
    with TestClient(create_app(portal.config, portal)) as client:
        set_up(client, portal)
        page = client.get("/engagement").text
        assert "Sunset over the bay" in page and "Where is this?" in page and "/engagement/1801/thumb" in page
        detail = client.get("/engagement/1801").text
        assert "Lisbon!" in detail and "Open on Instagram" in detail and "Gorgeous" in detail
        assert client.get("/engagement/1801/thumb").headers["content-type"] == "image/jpeg"
        assert client.get("/engagement/9999").status_code == 404
        dash = client.get("/").text
        assert "Likes &amp; comments" in dash and "See all" in dash


def test_carousel_picture_comes_from_its_first_photo(portal, graph, cdn):
    configure(portal)
    post(graph, "1805", "Three mugs", 5, 0, now() - 3600, kind="CAROUSEL_ALBUM")
    del graph.own_media["1805"]["media_url"]
    graph.own_media["1805"]["_children"] = [{"id": "c1", "media_type": "IMAGE", "media_url": PIC.format("c1")}]
    cdn.add(PIC.format("c1"), jpeg_bytes())
    run(engagement.check(portal))
    assert engagement.thumb_file(portal, "1805") is not None


def test_replying_to_comments(portal, graph, followed):
    new_id = run(engagement.reply(portal, "c1", "  Thank you Alice!  "))
    assert graph.comment_posts[-1] == ("replies", "c1", "Thank you Alice!")
    row = portal.db.one("SELECT * FROM comments WHERE id = ?", (new_id,))
    assert row["mine"] == 1 and row["parent_id"] == "c1" and row["username"] == "myshop"
    expected = 'Replied to @alice on "Sunset over the bay #goldenhour": Thank you Alice!'
    assert activity(portal, "comments")[-1] == expected
    # a reply to a reply goes to the top-level comment, as in the app
    portal.db.execute("INSERT INTO comments (id, media_id, parent_id, username, text, created_at, detected_at) "
                      "VALUES ('r9', '1801', 'c2', 'zed', 'me too', 1, 1)")
    run(engagement.reply(portal, "r9", "@zed thanks"))
    assert graph.comment_posts[-1] == ("replies", "c2", "@zed thanks")
    # the next check finds our reply under its real id and doesn't report it
    graph.comments["1801"] = [comment("c1", "alice", "Gorgeous", now() - 4000, replies=[
        {"id": new_id, "username": "myshop", "text": "Thank you Alice!", "timestamp": _iso(now())}])]
    graph.own_media["1801"]["comments_count"] = 3
    before = len(activity(portal, "comments"))
    run(engagement.check(portal))
    assert len(activity(portal, "comments")) == before
    assert portal.db.scalar("SELECT COUNT(*) FROM comments WHERE text = 'Thank you Alice!'") == 1


def test_reply_rules(portal, graph, followed):
    with pytest.raises(engagement.CommentError, match="empty"):
        run(engagement.reply(portal, "c1", "   "))
    with pytest.raises(engagement.CommentError, match="2200"):
        run(engagement.reply(portal, "c1", "x" * 2201))
    with pytest.raises(engagement.CommentError, match="isn't in the portal"):
        run(engagement.reply(portal, "nope", "hi"))
    run(engagement.set_hidden(portal, "c1", True))
    assert graph.hidden == {"c1": True}
    with pytest.raises(engagement.CommentError, match="hidden"):
        run(engagement.reply(portal, "c1", "hi"))
    run(engagement.set_hidden(portal, "c1", False))
    assert graph.hidden == {"c1": False}
    assert portal.db.scalar("SELECT hidden FROM comments WHERE id = 'c1'") == 0
    assert graph.comment_posts == []


def test_reply_without_permission_explains(portal, graph, followed):
    graph.comments_forbidden = True
    with pytest.raises(engagement.CommentError, match="instagram_manage_comments"):
        run(engagement.reply(portal, "c1", "hi"))
    assert portal.settings.get("engagement_comments") == "no_permission"
    assert "failed" in activity(portal, "comments")[-1]


def test_new_comment_on_a_post(portal, graph, followed):
    run(engagement.add_comment(portal, "1802", "First batch sold out, more on Friday!"))
    assert graph.comment_posts[-1] == ("comments", "1802", "First batch sold out, more on Friday!")
    assert portal.db.scalar("SELECT COUNT(*) FROM comments WHERE media_id = '1802' AND mine = 1") == 1


def test_reply_forms_in_the_pages(portal, graph, followed):
    with TestClient(create_app(portal.config, portal)) as client:
        set_up(client, portal)
        page = client.get("/engagement/1801")
        assert 'action="/engagement/1801/reply"' in page.text and 'value="c1"' in page.text
        csrf = csrf_of(page.text)
        r = client.post("/engagement/1801/reply", data={"csrf": csrf, "comment_id": "c1", "text": "Thanks!"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/engagement/1801#cc1"
        assert graph.comment_posts[-1] == ("replies", "c1", "Thanks!")
        assert "Thanks!" in client.get("/engagement/1801").text
        # from the overview, back to the overview
        r = client.post("/engagement/1801/reply", data={"csrf": csrf, "comment_id": "c2", "text": "Yes!",
                                                        "back": "overview"}, follow_redirects=False)
        assert r.headers["location"] == "/engagement"
        assert "You replied" in client.get("/engagement").text
        # a refused reply keeps the text
        graph.comments_forbidden = True
        r = client.post("/engagement/1801/reply", data={"csrf": csrf, "comment_id": "c1", "text": "lost?"})
        assert r.status_code == 400 and "instagram_manage_comments" in r.text and "not sent" in r.text
        assert "lost?" in r.text
        graph.comments_forbidden = False
        portal.settings.set("engagement_comments", "ok")
        r = client.post("/engagement/1801/hide", data={"csrf": csrf, "comment_id": "c2", "hide": "1"},
                        follow_redirects=False)
        assert r.status_code == 303 and graph.hidden == {"c2": True}
        assert "Unhide" in client.get("/engagement/1801").text
        r = client.post("/engagement/1802/comment", data={"csrf": csrf, "text": "New stock!"}, follow_redirects=False)
        assert r.headers["location"] == "/engagement/1802#comments"
        assert client.post("/engagement/1801/reply", data={"comment_id": "c1", "text": "x"}).status_code == 400
        assert client.post("/engagement/1801/reply", data={"csrf": csrf, "comment_id": "zzz",
                                                           "text": "x"}).status_code == 404



def test_failed_reply_keeps_the_text_in_the_box(portal, graph, followed):
    graph.fail_next["POST c1/replies"] = {"message": "Service temporarily unavailable", "code": 2, "status": 503}
    with TestClient(create_app(portal.config, portal)) as client:
        set_up(client, portal)
        csrf = csrf_of(client.get("/engagement/1801").text)
        r = client.post("/engagement/1801/reply", data={"csrf": csrf, "comment_id": "c1", "text": "try again"})
    assert r.status_code == 400 and "temporarily unavailable" in r.text
    assert "<details class=\"reply-box\" open>" in r.text and ">try again</textarea>" in r.text
