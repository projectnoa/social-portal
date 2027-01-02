import asyncio
import json
import shutil

import pytest

from conftest import configure
from social_portal import posts
from social_portal.timeutil import now


def run(coro):
    return asyncio.run(coro)


def new_post(portal, kind, paths, **kw):
    uploads = [posts.Upload(p, p.name, kw.pop("alt", "")) for p in paths]
    spec = posts.NewPost(kind=kind, files=uploads, status=kw.pop("status", "scheduled"),
                         scheduled_at=kw.pop("scheduled_at", now()), **kw)
    return posts.create_post(portal, spec)


async def no_sleep(_seconds):
    return None


def test_photo_post_publishes_and_cleans_up(portal, graph, s3, image_file):
    configure(portal)
    post_id, warnings = new_post(portal, "image", [image_file()], caption="Hello #world", alt="a red square",
                                 collaborators="@friend")
    assert warnings == []
    assert run(posts.run_due(portal)) == 1
    post = posts.get_post(portal.db, post_id)
    assert post["status"] == "published"
    assert post["permalink"].startswith("https://www.instagram.com/p/")
    (container,) = graph.containers.values()
    assert container["caption"] == "Hello #world" and container["alt_text"] == "a red square"
    assert container["collaborators"] == ["friend"]
    assert container["image_url"].startswith("https://bucket.example/social-portal-tmp/")
    assert "is_ai_generated" not in container
    assert s3.objects == {} and len(s3.deleted) == 1   # temporary file removed from the bucket
    assert portal.db.scalar("SELECT COUNT(*) FROM post_media WHERE s3_key IS NOT NULL") == 0


def test_carousel_children_then_parent(portal, graph, image_file, video_file):
    configure(portal)
    files = [image_file("a.jpg"), video_file("b.mp4", size="1080x1350"), image_file("c.png")]
    post_id, warnings = new_post(portal, "carousel", files, caption="three things", ai_label=True)
    run(posts.run_due(portal))
    assert posts.get_post(portal.db, post_id)["status"] == "published"
    containers = list(graph.containers.values())
    children, parent = containers[:3], containers[3]
    assert [("image_url" in c, c.get("media_type")) for c in children] == [(True, None), (False, "VIDEO"), (True, None)]
    assert all(c["is_carousel_item"] for c in children)
    assert parent["media_type"] == "CAROUSEL" and len(parent["children"].split(",")) == 3
    assert parent["is_ai_generated"] is True and parent["caption"] == "three things"


def test_reel_with_cover_waits_for_processing(portal, graph, video_file, image_file):
    configure(portal)
    post_id, _ = new_post(portal, "reel", [video_file()], caption="new reel",
                          cover=posts.Upload(image_file("cover.png", size=(1080, 1920)), "cover.png"),
                          share_to_feed=False)
    db = portal.db
    db.execute("UPDATE posts SET status = 'publishing', attempts = 1 WHERE id = ?", (post_id,))
    graph.status_script["ct_1"] = ["IN_PROGRESS", "IN_PROGRESS", "FINISHED"]
    assert run(posts.publish_post(portal, post_id, sleep=no_sleep)) == "published"
    reel = graph.containers["ct_1"]
    assert reel["media_type"] == "REELS" and reel["share_to_feed"] is False
    assert reel["cover_url"].startswith("https://bucket.example/") and reel["video_url"] != reel["cover_url"]


def test_story_image(portal, graph, image_file):
    configure(portal)
    post_id, _ = new_post(portal, "story", [image_file(size=(1080, 1920))], caption="ignored")
    run(posts.run_due(portal))
    assert graph.containers["ct_1"] == {"media_type": "STORIES", "image_url": graph.containers["ct_1"]["image_url"]}
    assert posts.get_post(portal.db, post_id)["caption"] == ""


def test_transient_error_retries_then_fails_with_alert(portal, graph, smtp, image_file):
    configure(portal)
    post_id, _ = new_post(portal, "image", [image_file()])
    db = portal.db
    for attempt in (1, 2):
        graph.fail_next["POST "] = {"message": "Instagram server error", "code": -1, "error_subcode": 2207001,
                                    "status": 500}
        run(posts.run_due(portal))
        post = posts.get_post(db, post_id)
        assert post["status"] == "scheduled" and post["attempts"] == attempt
        assert post["scheduled_at"] > now() + 200
        db.execute("UPDATE posts SET scheduled_at = ? WHERE id = ?", (now() - 1, post_id))
    graph.fail_next["POST "] = {"message": "Instagram server error", "code": -1, "error_subcode": 2207001,
                                "status": 500}
    run(posts.run_due(portal))
    post = posts.get_post(db, post_id)
    assert post["status"] == "failed" and "server error" in post["last_error"]
    assert smtp.sent and "wasn't published" in smtp.sent[-1]["subject"]


def test_permanent_error_fails_immediately(portal, graph, image_file):
    configure(portal)
    post_id, _ = new_post(portal, "image", [image_file()])
    graph.status_script["ct_1"] = ["ERROR"]
    run(posts.run_due(portal))
    assert posts.get_post(portal.db, post_id)["status"] == "failed"


def test_invalid_token_marks_connection(portal, graph, image_file):
    configure(portal)
    post_id, _ = new_post(portal, "image", [image_file()])
    graph.valid_tokens.clear()
    run(posts.run_due(portal))
    assert posts.get_post(portal.db, post_id)["status"] == "failed"
    assert portal.settings.get("ig_token_status") == "invalid"


def test_daily_limit_defers(portal, graph, image_file):
    configure(portal)
    graph.quota = (100, 100)
    post_id, _ = new_post(portal, "image", [image_file()])
    run(posts.run_due(portal))
    post = posts.get_post(portal.db, post_id)
    assert post["status"] == "scheduled" and post["scheduled_at"] > now() + 3000 and post["attempts"] == 0
    assert graph.containers == {}


def test_storage_failure_is_retried(portal, s3, image_file):
    configure(portal)
    s3.fail_upload = True
    post_id, _ = new_post(portal, "image", [image_file()])
    run(posts.run_due(portal))
    assert posts.get_post(portal.db, post_id)["status"] == "scheduled"


def test_restart_during_publish_does_not_duplicate(portal, graph, image_file):
    configure(portal)
    post_id, _ = new_post(portal, "image", [image_file()], caption="only once")

    async def go():
        await posts.run_due(portal)                       # publishes ct_1
        # pretend the process died right after asking Instagram to publish
        portal.db.execute("UPDATE posts SET status = 'publishing', published_at = NULL, ig_media_id = NULL, "
                          "publish_requested_at = ?, containers = ? WHERE id = ?",
                          (now(), json.dumps({"children": [], "main": "ct_1"}), post_id))
        await posts.recover(portal)
    run(go())
    post = posts.get_post(portal.db, post_id)
    assert post["status"] == "published" and post["ig_media_id"] == "media_ct_1"
    assert graph.published == ["ct_1"]


def test_create_post_rejects_bad_input(portal, image_file, video_file):
    configure(portal)
    with pytest.raises(posts.PostError, match="exactly one video"):
        new_post(portal, "reel", [image_file()])
    with pytest.raises(posts.PostError, match="past"):
        new_post(portal, "image", [image_file()], scheduled_at=now() - 3600)
    with pytest.raises(posts.PostError, match="collaborators"):
        new_post(portal, "image", [image_file()], collaborators="a b c d")
    assert portal.db.scalar("SELECT COUNT(*) FROM posts") == 0
    staging = portal.config.uploads_dir / "staging"
    assert not staging.exists() or not any(staging.iterdir())


def test_wrong_shape_is_refused_not_cropped(portal, image_file):
    configure(portal)
    with pytest.raises(posts.PostError, match="4:5"):
        new_post(portal, "image", [image_file("tall.png", size=(1080, 1920))], status="draft", scheduled_at=None)
    assert portal.db.scalar("SELECT COUNT(*) FROM posts") == 0


def test_edit_reorder_and_delete(portal, image_file):
    configure(portal)
    post_id, _ = new_post(portal, "carousel", [image_file("a.png"), image_file("b.png")], status="draft",
                          scheduled_at=None)
    items = [r for r in posts.post_media(portal.db, post_id) if r["role"] == "item"]
    first, second = items[0]["id"], items[1]["id"]
    posts.update_post(portal, post_id, caption="edited", collaborators="", alt_texts={first: "alt one"},
                      positions={first: 2, second: 1}, ai_label=False, share_to_feed=True,
                      status="scheduled", scheduled_at=now() + 3600)
    post = posts.get_post(portal.db, post_id)
    assert post["status"] == "scheduled" and post["caption"] == "edited"
    order = [r["id"] for r in posts.post_media(portal.db, post_id) if r["role"] == "item"]
    assert order == [second, first]
    folder = posts.post_dir(portal, post_id)
    assert folder.exists()
    posts.delete_post(portal, post_id)
    assert not folder.exists() and posts.get_post(portal.db, post_id) is None


def test_cleanup_of_old_published_files(portal, image_file):
    configure(portal)
    post_id, _ = new_post(portal, "image", [image_file()], status="draft", scheduled_at=None)
    portal.db.execute("UPDATE posts SET status = 'published', published_at = ? WHERE id = ?",
                      (now() - 30 * 86400, post_id))
    assert posts.cleanup_files(portal) == 1
    assert not posts.post_dir(portal, post_id).exists()
    shutil.rmtree(portal.config.uploads_dir, ignore_errors=True)
    assert posts.cleanup_files(portal) == 0
