"""Unified Login (new Meta apps): system-user tokens on graph.facebook.com."""

import asyncio

import pytest

from conftest import FB_TOKEN, ME, configure
from social_portal import dm, posts, workers
from social_portal.instagram import GraphError, InstagramClient, api_mode_for
from social_portal.timeutil import now

ALICE = {"id": "9001", "username": "alice"}
SHOP = {"id": ME["user_id"], "username": ME["username"]}


def unified(portal):
    configure(portal)
    portal.settings.update({"ig_token": FB_TOKEN, "ig_api": "facebook", "ig_token_expires_at": 0})


def test_token_type_detection():
    assert api_mode_for("IGAAabc") == "instagram"
    assert api_mode_for("EAAGabc") == "facebook"
    assert InstagramClient("EAAGabc").unified and not InstagramClient("IGAAabc").unified


def test_connect_finds_the_account(portal, graph):
    info = asyncio.run(portal.connect_instagram(FB_TOKEN))
    s = portal.settings
    assert info["username"] == "myshop"
    assert s.get("ig_api") == "facebook" and s.get("ig_user_id") == ME["user_id"]
    assert s.get("ig_token_expires_at") == 0 and s.get("ig_token_status") == "ok"
    hosts = {call[1] for call in graph.calls}
    assert "/v26.0/me/assigned_instagram_accounts" in hosts


def test_connect_with_several_accounts_needs_an_id(portal, graph):
    graph.assigned.append({"id": "17841400000000002", "username": "otheraccount"})
    with pytest.raises(ValueError, match="several Instagram accounts"):
        asyncio.run(portal.connect_instagram(FB_TOKEN))
    asyncio.run(portal.connect_instagram(FB_TOKEN, account_id=f" {ME['user_id']} "))
    assert portal.settings.get("ig_user_id") == ME["user_id"]


def test_connect_without_assigned_account(portal, graph):
    graph.assigned.clear()
    with pytest.raises(GraphError, match="no Instagram account"):
        asyncio.run(portal.connect_instagram(FB_TOKEN))
    assert portal.settings.get("ig_token") == ""


def test_inbox_reply_and_publish_on_the_facebook_host(portal, graph, image_file):
    unified(portal)
    t = now()
    graph.add_message("c_1", "m_1", ALICE, SHOP, "Hi from the new API", t - 600)
    post_id, _ = posts.create_post(portal, posts.NewPost(
        kind="image", files=[posts.Upload(image_file(), "photo.png")], status="scheduled", scheduled_at=t))

    async def go():
        await dm.poll(portal)
        await dm.send_reply(portal, "c_1", "Thanks!")
        await posts.run_due(portal)
        await workers.snapshot_stats(portal)
    asyncio.run(go())
    assert portal.db.scalar("SELECT text FROM messages WHERE id = 'm_1'") == "Hi from the new API"
    assert graph.sent[0]["message"]["text"] == "Thanks!"
    assert posts.get_post(portal.db, post_id)["status"] == "published"
    assert portal.db.scalar("SELECT followers FROM stats") == 1234
    paths = [call[1] for call in graph.calls]
    assert f"/v26.0/{ME['user_id']}/conversations" in paths and f"/v26.0/{ME['user_id']}/messages" in paths
    assert not any(p.startswith("/v26.0/me/") for p in paths)  # "me" is the system user on this host


def test_no_weekly_renewal_for_system_user_tokens(portal, graph):
    unified(portal)
    portal.settings.set("ig_token_saved_at", now() - 30 * 86400)
    assert asyncio.run(workers.refresh_token_if_due(portal)) is False
    assert asyncio.run(workers.refresh_token_if_due(portal, force=True)) is False
    assert not any(call[1] == "/refresh_access_token" for call in graph.calls)
    assert portal.settings.get("ig_token") == FB_TOKEN


def test_instagram_login_tokens_still_work(portal, graph):
    info = asyncio.run(portal.connect_instagram("IGAAtesttoken"))
    assert info["account_type"] == "BUSINESS" and portal.settings.get("ig_api") == "instagram"
    assert portal.settings.get("ig_token_expires_at") > now() + 59 * 86400
