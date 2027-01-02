"""Shared items in DMs: reading them, keeping copies, showing them and emailing them."""

from __future__ import annotations

import asyncio
import json
import subprocess

from conftest import ME, configure, jpeg_bytes
from fastapi.testclient import TestClient
from test_web import set_up

from social_portal import cdn as cdn_module
from social_portal import dm, dm_media, mailer
from social_portal.timeutil import now
from social_portal.web.app import create_app

SHOP = {"id": ME["user_id"], "username": ME["username"]}
ALICE = {"id": "5001", "username": "alice"}
LOOK = "https://lookaside.fbsbx.com/ig_messaging_cdn/?asset_id={}&signature=abc"


def run(coro):
    return asyncio.run(coro)


def mp4_bytes(tmp_path) -> bytes:
    path = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x568:rate=25",
                    "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


def test_extract_reads_every_kind():
    msg = {
        "attachments": {"data": [
            {"image_data": {"url": LOOK.format(1), "preview_url": LOOK.format(2)}},
            {"video_data": {"url": LOOK.format(3), "preview_url": LOOK.format(4)}},
            {"image_data": {"url": LOOK.format(5), "render_as_sticker": True}},
            {"audio_data": {"url": LOOK.format(6)}},
            {"file_url": "https://cdn.fbsbx.com/doc.pdf", "name": "menu.pdf"},
        ]},
        "shares": {"data": [{"type": "ig_reel", "url": LOOK.format(7), "name": "Sunset timelapse", "id": "180001"},
                            {"type": "ig_post", "link": LOOK.format(8), "name": "New menu!", "id": "180002"}]},
        "story": {"mention": {"link": LOOK.format(9), "id": "st1"}},
        "is_unsupported": True,
    }
    found = dm.extract_attachments(msg)
    assert [a["type"] for a in found] == ["image", "video", "sticker", "audio", "file", "reel", "post",
                                          "story_mention", "unsupported"]
    assert found[0]["preview"] == LOOK.format(2) and found[1]["preview"] == LOOK.format(4)
    assert "preview" not in found[3] and "preview" not in found[4]      # voice messages and files aren't pictures
    assert found[5]["title"] == "Sunset timelapse" and found[5]["media_id"] == "180001"
    assert found[7]["preview"] == LOOK.format(9)
    assert dm.snippet("", found[5:7]) == "[shared reel, shared post]"


def test_instagram_page_links_become_the_permalink():
    found = dm.extract_attachments({"shares": {"data": [{"link": "https://www.instagram.com/p/abc/"}]}})
    assert found[0]["permalink"] == "https://www.instagram.com/p/abc/" and "preview" not in found[0]


def test_duplicate_share_listed_twice_is_kept_once():
    msg = {"attachments": {"data": [{"type": "ig_post", "payload": {"url": LOOK.format(1), "title": "Hi",
                                                                    "ig_post_media_id": "1801"}}]},
           "shares": {"data": [{"type": "ig_post", "url": LOOK.format(1), "name": "Hi", "id": "1801"}]}}
    assert len(dm.extract_attachments(msg)) == 1


def test_copies_are_kept_shown_and_emailed(portal, graph, cdn, smtp, tmp_path):
    configure(portal)
    t = now()
    graph.add_message("c_1", "m_0", ALICE, SHOP, "hello", t - 7200)
    run(dm.poll(portal))                                   # first check: import quietly
    cdn.add(LOOK.format(1), jpeg_bytes())
    cdn.add(LOOK.format(2), jpeg_bytes((300, 400)))
    cdn.add(LOOK.format(7), mp4_bytes(tmp_path), "video/mp4")
    cdn.add(LOOK.format(9), jpeg_bytes((1080, 1920), (200, 40, 90)))
    graph.add_message("c_1", "m_1", ALICE, SHOP, "look at these", t - 60,
                      attachments={"data": [{"image_data": {"url": LOOK.format(1), "preview_url": LOOK.format(2)}}]},
                      shares={"data": [{"type": "ig_reel", "url": LOOK.format(7), "name": "Sunset timelapse"}]},
                      story={"mention": {"link": LOOK.format(9), "id": "st1"}})
    assert run(dm.poll(portal)) == 1
    row = portal.db.one("SELECT rowid, * FROM messages WHERE id = 'm_1'")
    assert row["media_state"] == "done"
    items = json.loads(row["attachments"])
    photo, reel, story = items
    assert photo["thumb"] and photo["image"]
    assert reel["video"].endswith(".mp4") and reel["thumb"]              # preview made from the video
    assert story["image"] and story["thumb"]
    folder = dm_media.media_dir(portal)
    assert (folder / reel["video"]).stat().st_size > 1000

    # the email carries the previews and links that work away from home
    assert run(dm.send_new_message_emails(portal)) == 1
    mail = smtp.sent[-1]
    assert len(mail["images"]) == 3
    cids = [cid for cid, _ in mail["images"]]
    assert all(f"cid:{cid}" in mail["html"] for cid in cids)
    assert "Sunset timelapse" in mail["html"] and "Open the original" in mail["html"]
    assert LOOK.format(7).replace("&", "&amp;") in mail["html"] and LOOK.format(7) in mail["text"]

    # the conversation page shows the copies; the files are served to the logged-in user only
    with TestClient(create_app(portal.config, portal)) as client:
        set_up(client, portal)
        page = client.get("/inbox/c_1").text
        assert f"/dm-media/{row['rowid']}/1/video" in page and f"/dm-media/{row['rowid']}/0/thumb" in page
        assert "Story mention" in page and "Sunset timelapse" in page
        file = client.get(f"/dm-media/{row['rowid']}/1/video")
        assert file.status_code == 200 and file.headers["content-type"] == "video/mp4"
        assert client.get(f"/dm-media/{row['rowid']}/5/thumb").status_code == 404
        assert client.get(f"/dm-media/{row['rowid']}/0/nope").status_code == 404
        client.post("/logout", data={"csrf": __import__("test_web").csrf_of(client.get("/settings").text)})
        assert client.get(f"/dm-media/{row['rowid']}/0/thumb", follow_redirects=False).status_code == 303


def test_email_without_content_has_no_pictures(portal, graph, cdn, smtp):
    configure(portal)
    portal.settings.set("notify_content", "none")
    t = now()
    graph.add_message("c_1", "m_0", ALICE, SHOP, "hello", t - 7200)
    run(dm.poll(portal))
    cdn.add(LOOK.format(1), jpeg_bytes())
    graph.add_message("c_1", "m_1", ALICE, SHOP, "", t - 60,
                      attachments={"data": [{"image_data": {"url": LOOK.format(1)}}]})
    run(dm.poll(portal))
    run(dm.send_new_message_emails(portal))
    assert smtp.sent[-1]["images"] == [] and "lookaside" not in smtp.sent[-1]["html"]
    assert "[photo]" in smtp.sent[-1]["html"]


def test_own_post_gets_its_instagram_link(portal, graph, cdn):
    configure(portal)
    graph.own_media["178001"] = {"id": "178001", "permalink": "https://www.instagram.com/p/OWN1/",
                                 "caption": "Our new menu", "media_type": "IMAGE",
                                 "media_url": "https://scontent.cdninstagram.com/own.jpg"}
    cdn.add("https://scontent.cdninstagram.com/own.jpg", jpeg_bytes())
    graph.add_message("c_1", "m_1", ALICE, SHOP, "", now() - 60,
                      shares={"data": [{"type": "ig_post", "id": "178001"}]})
    run(dm.poll(portal))
    item = json.loads(portal.db.scalar("SELECT attachments FROM messages WHERE id = 'm_1'"))[0]
    assert item["permalink"] == "https://www.instagram.com/p/OWN1/"
    assert item["title"] == "Our new menu" and item["thumb"]


def test_someone_elses_post_keeps_the_picture_only(portal, graph, cdn):
    configure(portal)
    cdn.add(LOOK.format(8), jpeg_bytes())
    graph.add_message("c_1", "m_1", ALICE, SHOP, "", now() - 60,
                      shares={"data": [{"type": "ig_post", "url": LOOK.format(8), "id": "179999", "name": "cute"}]})
    run(dm.poll(portal))
    item = json.loads(portal.db.scalar("SELECT attachments FROM messages WHERE id = 'm_1'"))[0]
    assert "permalink" not in item and item["thumb"] and item["url"] == LOOK.format(8)


def test_fields_an_api_version_lacks_are_dropped(portal, graph, cdn):
    configure(portal)
    graph.reject_fields = {"link", "mime_type"}
    cdn.add(LOOK.format(7), jpeg_bytes())
    graph.add_message("c_1", "m_1", ALICE, SHOP, "reel!", now() - 60,
                      shares={"data": [{"type": "ig_reel", "url": LOOK.format(7)}]})
    run(dm.poll(portal))
    client = portal.ig()
    assert "link" not in client.message_fields["shares"] and "mime_type" not in client.message_fields["attachments"]
    assert client.extended_message_fields
    item = json.loads(portal.db.scalar("SELECT attachments FROM messages WHERE id = 'm_1'"))[0]
    assert item["type"] == "reel" and item["thumb"]


def test_expired_links_are_not_retried(portal, graph, cdn):
    configure(portal)
    cdn.add(LOOK.format(1), b"gone", "text/plain", status=403)
    graph.add_message("c_1", "m_1", ALICE, SHOP, "", now() - 60,
                      story={"reply_to": {"link": LOOK.format(1), "id": "st"}})
    run(dm.poll(portal))
    row = portal.db.one("SELECT * FROM messages WHERE id = 'm_1'")
    item = json.loads(row["attachments"])[0]
    assert row["media_state"] == "done" and "expired" in item["note"] and "thumb" not in item


def test_network_errors_are_retried_then_given_up(portal, graph, cdn):
    configure(portal)
    cdn.add(LOOK.format(1), b"", "image/jpeg", status=503)
    graph.add_message("c_1", "m_1", ALICE, SHOP, "", now() - 60,
                      attachments={"data": [{"image_data": {"url": LOOK.format(1)}}]})
    run(dm.poll(portal))
    assert portal.db.scalar("SELECT media_state FROM messages WHERE id = 'm_1'") == "pending"
    run(dm_media.cache_pending(portal))
    cdn.add(LOOK.format(1), jpeg_bytes())                  # works on the third try
    run(dm_media.cache_pending(portal))
    row = portal.db.one("SELECT * FROM messages WHERE id = 'm_1'")
    assert row["media_state"] == "done" and json.loads(row["attachments"])[0]["thumb"]
    assert row["media_tries"] == 3


def test_only_meta_media_hosts_are_fetched(portal, graph, cdn):
    configure(portal)
    cdn.redirects[LOOK.format(1)] = "https://evil.example/steal.jpg"
    cdn.add("https://evil.example/steal.jpg", jpeg_bytes())
    graph.add_message("c_1", "m_1", ALICE, SHOP, "", now() - 60,
                      attachments={"data": [{"image_data": {"url": LOOK.format(1)}},
                                            {"image_data": {"url": "https://example.org/x.jpg"}}]})
    run(dm.poll(portal))
    assert "https://evil.example/steal.jpg" not in cdn.requests
    assert "https://example.org/x.jpg" not in cdn.requests
    first = json.loads(portal.db.scalar("SELECT attachments FROM messages WHERE id = 'm_1'"))[0]
    assert "thumb" not in first and "Instagram's media servers" in first["note"]
    assert not cdn_module.allowed("http://lookaside.fbsbx.com/x") and cdn_module.allowed(LOOK.format(1))
    assert not cdn_module.allowed("https://fbsbx.com.evil.example/x")


def test_too_large_videos_are_not_kept(portal, graph, cdn, monkeypatch):
    configure(portal)
    monkeypatch.setattr(dm_media, "VIDEO_MAX_BYTES", 1000)
    cdn.add(LOOK.format(3), b"\x00" * 5000, "video/mp4")
    cdn.add(LOOK.format(4), jpeg_bytes((200, 300)))
    graph.add_message("c_1", "m_1", ALICE, SHOP, "", now() - 60,
                      attachments={"data": [{"video_data": {"url": LOOK.format(3), "preview_url": LOOK.format(4)}}]})
    run(dm.poll(portal))
    item = json.loads(portal.db.scalar("SELECT attachments FROM messages WHERE id = 'm_1'"))[0]
    assert item["thumb"] and "video" not in item


def test_mailer_embeds_pictures():
    cfg = mailer.SmtpSettings("smtp.example.com", 587, "starttls", "", "", "portal@example.com", ["me@example.com"])
    msg = mailer.build_message(cfg, "Hi", "text", "<img src=\"cid:pic1\">", images=[("pic1", jpeg_bytes((10, 10)))])
    html_part = msg.get_payload()[1]
    assert html_part.get_content_type() == "multipart/related"
    image = html_part.get_payload()[1]
    assert image["Content-ID"] == "<pic1>" and image.get_content_type() == "image/jpeg"


def test_old_video_copies_are_pruned(portal):
    folder = dm_media.media_dir(portal)
    folder.mkdir(parents=True)
    old, thumb = folder / "1-0-0.mp4", folder / "1-0.thumb.jpg"
    old.write_bytes(b"x")
    thumb.write_bytes(b"x")
    import os
    os.utime(old, (now() - 100 * 86400,) * 2)
    assert dm_media.prune_videos(portal) == 1
    assert not old.exists() and thumb.exists()


def test_upgrade_from_0_3_keeps_old_messages_showing(tmp_path):
    import sqlite3

    from social_portal.config import Config
    from social_portal.core import Portal
    from social_portal.db import MIGRATIONS

    data = tmp_path / "old"
    data.mkdir()
    conn = sqlite3.connect(data / "portal.db")
    for number, script in enumerate(MIGRATIONS[:2], start=1):
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    conn.execute("INSERT INTO conversations (id, peer_username, last_inbound_at, last_message_at) "
                 "VALUES ('c_old', 'alice', 1, 1)")
    conn.execute("INSERT INTO messages (id, conversation_id, direction, text, attachments, created_at, detected_at) "
                 "VALUES ('m_old', 'c_old', 'in', '', ?, 1, 1)",
                 (json.dumps([{"type": "image", "url": "https://cdn.example/old.jpg"},
                              {"type": "share", "url": "https://www.instagram.com/p/abc/"}]),))
    conn.commit()
    conn.close()
    portal = Portal(Config(data_dir=data, workers=False))
    assert portal.db.schema_version == 3
    assert portal.db.scalar("SELECT media_state FROM messages WHERE id = 'm_old'") is None
    with TestClient(create_app(portal.config, portal)) as client:
        set_up(client, portal)
        page = client.get("/inbox/c_old").text
    assert 'src="https://cdn.example/old.jpg"' in page          # as before: Instagram's own link
    assert "https://www.instagram.com/p/abc/" in page
