"""Background jobs that run inside the web server process."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from . import activity, digest, dm, dm_media, engagement, posts, replies
from .core import NotConnected, Portal
from .instagram import GraphError
from .timeutil import fmt, now

log = logging.getLogger("social_portal")

TOKEN_REFRESH_EVERY = 7 * 86400
TOKEN_MIN_AGE = 86400 + 600        # Meta only refreshes tokens at least 24 h old
TOKEN_WARN_DAYS = 10
DM_FAILING_ALERT_AFTER = 3600


async def dm_job(portal: Portal) -> None:
    s = portal.settings
    if not s.get("ig_token") or s.get("ig_token_status") == "invalid":
        return
    try:
        await dm.poll(portal)
    except GraphError as exc:
        if exc.token_invalid:
            await portal.mark_token_invalid(exc)
            return
        await _dm_failed(portal, str(exc))
    except NotConnected:
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("inbox check failed")
        await _dm_failed(portal, f"{type(exc).__name__}: {exc}")
    else:
        if s.get("dm_failing_since"):
            portal.record("dm", "Inbox checks are working again")
            portal.clear_alert("dm_failing")
        s.update({"dm_last_error": "", "dm_failing_since": 0})


async def _dm_failed(portal: Portal, message: str) -> None:
    s = portal.settings
    t = now()
    first = not s.get("dm_failing_since")
    s.update({"dm_last_error": message, "dm_last_poll_at": t, "dm_failing_since": s.get("dm_failing_since") or t})
    if first:
        portal.record("dm", f"Inbox check failed: {message}", "warn")
    if t - s.get("dm_failing_since") >= DM_FAILING_ALERT_AFTER:
        await portal.alert("dm_failing", "new messages aren't being checked",
                           f"The portal hasn't been able to check your Instagram inbox since "
                           f"{fmt(s.get('dm_failing_since'), portal.tz)}.\n\nLast error: {message}",
                           link="/", cooldown_hours=12)


async def engagement_job(portal: Portal) -> None:
    s = portal.settings
    if not s.get("engagement_enabled") or not s.get("ig_token") or s.get("ig_token_status") == "invalid":
        return
    try:
        await engagement.check(portal)
    except GraphError as exc:
        if exc.token_invalid:
            await portal.mark_token_invalid(exc)
            return
        if not s.get("engagement_last_error"):
            portal.record("likes", f"Couldn't read likes and comments: {exc}", "warn")
        s.set("engagement_last_error", str(exc))
    except NotConnected:
        return


async def notify_job(portal: Portal) -> None:
    await dm.send_new_message_emails(portal)
    await dm.send_reminders(portal)


async def replies_job(portal: Portal) -> None:
    await replies.check_mailbox(portal)


async def publish_job(portal: Portal) -> None:
    await posts.run_due(portal)


async def digest_job(portal: Portal) -> None:
    await digest.run_if_due(portal)


async def refresh_token_if_due(portal: Portal, force: bool = False) -> bool:
    """Renew the token weekly (or now with force=True). Returns True if it was renewed."""
    s = portal.settings
    if not s.get("ig_token") or s.get("ig_token_status") == "invalid":
        return False
    if s.get("ig_api") == "facebook":
        return False  # Unified login system-user tokens are renewed in the App Dashboard, if they expire at all
    t = now()
    last = max(s.get("ig_token_saved_at"), s.get("ig_token_refreshed_at"))
    expires = s.get("ig_token_expires_at")
    due = force or t - last >= TOKEN_REFRESH_EVERY or (expires and expires - t < 14 * 86400)
    if not due or (not force and t - last < TOKEN_MIN_AGE):
        return False
    try:
        token, expires_in = await portal.ig().refresh_token()
    except GraphError as exc:
        if exc.token_invalid:
            await portal.mark_token_invalid(exc)
            return False
        portal.record("instagram", f"Couldn't renew the access token: {exc}", "warn")
        if expires and expires - t < TOKEN_WARN_DAYS * 86400:
            await portal.alert("token_expiring", "the Instagram access token expires soon",
                               f"The token expires on {fmt(expires, portal.tz)} and renewing it failed: {exc}\n\n"
                               "If it expires you'll need your Instagram password to make a new one.",
                               link="/settings#instagram", cooldown_hours=48)
        return False
    s.update({"ig_token": token, "ig_token_refreshed_at": t,
              "ig_token_expires_at": t + (expires_in or 60 * 86400), "ig_token_status": "ok"})
    portal.record("instagram", f"Access token renewed - valid until {fmt(s.get('ig_token_expires_at'), portal.tz)}")
    portal.clear_alert("token_expiring")
    return True


async def snapshot_stats(portal: Portal) -> None:
    s = portal.settings
    if not s.get("ig_token") or s.get("ig_token_status") == "invalid":
        return
    day = fmt(now(), portal.tz, "%Y-%m-%d")
    if portal.db.one("SELECT 1 FROM stats WHERE day = ?", (day,)):
        return
    try:
        data = await portal.ig().stats()
    except GraphError as exc:
        log.info("account stats unavailable: %s", exc)
        return
    portal.db.execute("INSERT OR REPLACE INTO stats (day, followers, follows, media_count) VALUES (?, ?, ?, ?)",
                      (day, data.get("followers_count"), data.get("follows_count"), data.get("media_count")))


async def maintenance_job(portal: Portal) -> None:
    await refresh_token_if_due(portal)
    await snapshot_stats(portal)
    await asyncio.to_thread(posts.cleanup_files, portal)
    await asyncio.to_thread(dm_media.prune_videos, portal)
    if portal.storage_configured():
        await posts.cleanup_bucket(portal)
    activity.prune(portal.db)


class Workers:
    def __init__(self, portal: Portal):
        self.portal = portal
        self.tasks: list[asyncio.Task] = []

    def start(self) -> None:
        p = self.portal
        self.tasks = [
            asyncio.create_task(self._loop("dm", lambda: p.settings.get("poll_interval"), dm_job, delay=5)),
            asyncio.create_task(self._loop("notify", lambda: 15, notify_job, delay=10)),
            asyncio.create_task(self._loop("replies", lambda: p.settings.get("poll_interval"), replies_job, delay=12)),
            asyncio.create_task(self._loop("publish", lambda: 20, publish_job, delay=8, startup=posts.recover)),
            asyncio.create_task(self._loop("digest", lambda: 60, digest_job, delay=30)),
            asyncio.create_task(self._loop("engagement", lambda: engagement.CHECK_EVERY, engagement_job, delay=45)),
            asyncio.create_task(self._loop("cleanup", lambda: 3600, maintenance_job, delay=60)),
        ]

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []

    async def _loop(self, name: str, interval: Callable[[], int], job: Callable[[Portal], Awaitable[None]],
                    delay: float = 0, startup: Callable[[Portal], Awaitable[None]] | None = None) -> None:
        event = self.portal.event(name)
        await asyncio.sleep(delay * self.portal.worker_start_delay)
        if startup is not None:
            try:
                await startup(self.portal)
            except Exception:  # noqa: BLE001
                log.exception("%s startup step failed", name)
        while True:
            event.clear()
            try:
                await job(self.portal)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the loop alive
                log.exception("background job %s failed", name)
            try:
                await asyncio.wait_for(event.wait(), timeout=max(5, interval()))
            except TimeoutError:
                pass
