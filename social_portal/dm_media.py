"""Copies of what people share in DMs: photos, videos, voice messages, shared posts and reels,
and the stories they mention you in or reply to.

Each message's items are stored as JSON in messages.attachments. After a message is saved the
portal downloads the pictures (and videos up to a size limit) while Instagram's links still
work, makes a small preview, and records the file names in the same JSON:
    {"type": "reel", "url": ..., "preview": ..., "title": ..., "permalink": ...,
     "thumb": "12-0.thumb.jpg", "image": "12-0.jpg", "video": "12-0.mp4"}
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from . import cdn
from .core import NotConnected
from .instagram import GraphError
from .timeutil import now

log = logging.getLogger("social_portal")

MAX_TRIES = 3
PER_RUN = 30
IMAGE_MAX_BYTES = 20 * 1024 * 1024
VIDEO_MAX_BYTES = 40 * 1024 * 1024
AUDIO_MAX_BYTES = 20 * 1024 * 1024
KEEP_VIDEOS_DAYS = 90            # videos take space; pictures and previews are kept
VARIANTS = ("thumb", "image", "video", "audio")


def media_dir(portal) -> Path:
    return portal.config.data_dir / "dm-media"


def needs_caching(items: list[dict]) -> bool:
    return any(cdn.allowed(i.get("preview")) or cdn.allowed(i.get("url"))
               or (i.get("type") in ("post", "reel") and i.get("media_id")) for i in items)


def file_for(portal, items: list[dict], index: int, variant: str) -> Path | None:
    if variant not in VARIANTS or not 0 <= index < len(items):
        return None
    name = items[index].get(variant)
    if not isinstance(name, str) or "/" in name or "\\" in name or name.startswith("."):
        return None
    path = media_dir(portal) / name
    return path if path.is_file() else None


async def _look_up_post(portal, item: dict) -> None:
    """Shared posts and reels: the API can tell us the link and picture of our own posts."""
    if item.get("looked_up") or item.get("type") not in ("post", "reel") or not item.get("media_id"):
        return
    item["looked_up"] = True
    try:
        info = await portal.ig().media_details(str(item["media_id"]))
    except (GraphError, NotConnected):
        return  # someone else's post: only the picture Instagram sent is available
    if info.get("permalink", "").startswith("https://"):
        item["permalink"] = info["permalink"]
    if not item.get("title") and info.get("caption"):
        item["title"] = str(info["caption"])[:300]
    if not item.get("preview"):
        item["preview"] = info.get("thumbnail_url") or info.get("media_url")
    if info.get("username"):
        item["owner"] = info["username"]


async def _cache_item(portal, http, rowid: int, index: int, item: dict) -> bool:
    """Download what's missing. True when nothing is left to retry."""
    await _look_up_post(portal, item)
    folder = media_dir(portal)
    url_limit = {"image": IMAGE_MAX_BYTES, "sticker": IMAGE_MAX_BYTES, "audio": AUDIO_MAX_BYTES}.get(
        item.get("type"), VIDEO_MAX_BYTES)
    sources: list[tuple[str, int]] = []
    for key, limit in (("preview", IMAGE_MAX_BYTES), ("url", url_limit)):
        src = item.get(key)
        if cdn.allowed(src) and src not in [s for s, _ in sources]:
            sources.append((src, limit))
    fetched = item.setdefault("fetched", [])
    done = True
    for number, (src, limit) in enumerate(sources):
        if src in fetched:
            continue
        try:
            path, ctype = await cdn.download(http, src, folder / f"{rowid}-{index}-{number}", limit)
        except cdn.FetchError as exc:
            item["note"] = str(exc)
            if exc.permanent:
                fetched.append(src)
            else:
                done = False
            continue
        fetched.append(src)
        main = ctype.split("/")[0]
        too_big = {"image": IMAGE_MAX_BYTES, "audio": AUDIO_MAX_BYTES}.get(main)
        if item.get(main) or (too_big and path.stat().st_size > too_big):
            path.unlink(missing_ok=True)  # already have one of these, or not worth keeping
            continue
        item[main] = path.name
        item.pop("note", None)
        if main in ("image", "video") and not item.get("thumb"):
            thumb = folder / f"{rowid}-{index}.thumb.jpg"
            if cdn.make_thumb(path, thumb):
                item["thumb"] = thumb.name
    if not fetched:
        item.pop("fetched")
    return done


async def cache_message(portal, http, row) -> bool:
    items = json.loads(row["attachments"] or "[]")
    finished = True
    for index, item in enumerate(items):
        if isinstance(item, dict):
            finished &= await _cache_item(portal, http, row["rid"], index, item)
    tries = row["media_tries"] + 1
    state = "done" if finished else ("failed" if tries >= MAX_TRIES else "pending")
    portal.db.execute("UPDATE messages SET attachments = ?, media_state = ?, media_tries = ? WHERE id = ?",
                      (json.dumps(items), state, tries, row["id"]))
    return finished


async def cache_pending(portal, limit: int = PER_RUN) -> int:
    """Keep copies of shared items of recently found messages. Returns how many were handled."""
    rows = portal.db.query("SELECT rowid AS rid, id, attachments, media_tries FROM messages "
                           "WHERE media_state = 'pending' ORDER BY created_at DESC LIMIT ?", (limit,))
    if not rows:
        return 0
    media_dir(portal).mkdir(parents=True, exist_ok=True)
    async with cdn.client(portal.http_transport) as http:
        for row in rows:
            try:
                await cache_message(portal, http, row)
            except Exception:  # noqa: BLE001 - one bad item shouldn't stop the others
                log.exception("keeping a copy of message %s's media failed", row["id"])
                portal.db.execute("UPDATE messages SET media_tries = media_tries + 1, media_state = "
                                  "CASE WHEN media_tries + 1 >= ? THEN 'failed' ELSE media_state END WHERE id = ?",
                                  (MAX_TRIES, row["id"]))
    return len(rows)


def inline_images(portal, items: list[dict], limit: int) -> list[tuple[int, Path]]:
    """(index, preview file) of the items that have a preview, for pictures in emails."""
    found = []
    for index in range(len(items)):
        if len(found) >= limit:
            break
        path = file_for(portal, items, index, "thumb")
        if path is not None:
            found.append((index, path))
    return found


def prune_videos(portal, keep_days: int = KEEP_VIDEOS_DAYS) -> int:
    """Delete video copies older than keep_days (their previews stay)."""
    folder = media_dir(portal)
    if not folder.exists():
        return 0
    cutoff = now() - keep_days * 86400
    removed = 0
    for path in folder.iterdir():
        if path.suffix.lower() in (".mp4", ".mov", ".webm") and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    return removed
