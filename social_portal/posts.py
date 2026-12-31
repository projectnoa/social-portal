"""Posts: created from uploaded files in the portal, published on schedule.

Publishing (Instagram's container flow):
  1. upload each file to the bucket and make a temporary link
  2. create a media container per file (Meta downloads the file from the link)
  3. wait until Meta has processed it (status FINISHED)
  4. publish the container, then delete the files from the bucket
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import media
from .instagram import TRANSIENT_SUBCODES, GraphError, InstagramClient
from .storage import StorageError
from .timeutil import now

log = logging.getLogger("social_portal")

MAX_ATTEMPTS = 3
RETRY_DELAYS = (5 * 60, 15 * 60)
READY_TIMEOUT = 15 * 60
STATUSES = ("draft", "scheduled", "publishing", "published", "failed")


class PostError(Exception):
    pass


class PublishError(Exception):
    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


@dataclass
class Upload:
    path: Path              # temporary file as received
    original_name: str
    alt_text: str = ""


@dataclass
class NewPost:
    kind: str
    files: list[Upload]
    caption: str = ""
    collaborators: str = ""
    cover: Upload | None = None
    share_to_feed: bool = True
    thumb_offset_ms: int | None = None
    ai_label: bool = False
    status: str = "draft"            # draft | scheduled
    scheduled_at: int | None = None
    warnings: list[str] = field(default_factory=list)


def post_dir(portal, post_id: int) -> Path:
    return portal.config.uploads_dir / "posts" / str(post_id)


def thumb_path(path: Path) -> Path:
    return path.with_name(path.name + ".thumb.jpg")


def make_thumbnail(info: media.MediaInfo) -> None:
    target = thumb_path(info.path)
    try:
        if info.media_type == "image":
            from PIL import Image

            with Image.open(info.path) as im:
                im.thumbnail((480, 480))
                im.convert("RGB").save(target, "JPEG", quality=80)
        else:
            offset = "1" if (info.duration or 0) > 2 else "0"
            subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", offset, "-i", str(info.path),
                            "-frames:v", "1", "-vf", "scale=480:-2", str(target)],
                           capture_output=True, timeout=60, check=False)
    except Exception as exc:  # a missing preview is not worth failing the upload
        log.warning("thumbnail for %s failed: %s", info.path, exc)


def options_of(post) -> dict:
    try:
        return json.loads(post["options"] or "{}")
    except ValueError:
        return {}


def validate_schedule(status: str, scheduled_at: int | None) -> None:
    if status == "scheduled" and not scheduled_at:
        raise PostError("pick a date and time, or choose 'Post now'")
    if status == "scheduled" and scheduled_at and scheduled_at < now() - 300:
        raise PostError("that time is in the past")


def create_post(portal, new: NewPost) -> tuple[int, list[str]]:
    """Check and prepare the files, then store the post. Blocking - run it in a thread."""
    if new.kind not in media.KINDS:
        raise PostError(f"unknown post type '{new.kind}'")
    problems = media.caption_problems(new.caption) if new.kind != "story" else []
    try:
        collaborators = media.parse_collaborators(new.collaborators) if new.kind != "story" else []
    except media.MediaError as exc:
        problems.append(str(exc))
    validate_schedule(new.status, new.scheduled_at)
    if not new.files:
        problems.append("add at least one image or video")
    if problems:
        raise PostError("; ".join(problems))

    staging = portal.config.uploads_dir / "staging" / secrets.token_hex(8)
    staging.mkdir(parents=True)
    warnings: list[str] = []
    prepared: list[tuple[str, Upload, media.MediaInfo]] = []
    try:
        kinds = []
        for upload in new.files:
            kind = media.sniff(upload.path)
            if not kind:
                raise PostError(f"{upload.original_name}: not an image or video this portal can read")
            kinds.append(kind)
        problems = media.composition_problems(new.kind, kinds, has_cover=new.cover is not None)
        if problems:
            raise PostError("; ".join(problems))
        for index, (upload, kind) in enumerate(zip(new.files, kinds, strict=True), start=1):
            try:
                if kind == "image":
                    info = media.prepare_image(upload.path, staging / f"{index:02d}.jpg",
                                               media.image_purpose(new.kind))
                else:
                    info = media.prepare_video(upload.path, staging / f"{index:02d}.mp4",
                                               media.video_purpose(new.kind))
            except media.MediaError as exc:
                raise PostError(f"{upload.original_name}: {exc}") from exc
            warnings += [f"{upload.original_name}: {w}" for w in info.warnings]
            prepared.append(("item", upload, info))
        if new.kind == "carousel":
            shapes = {media.ratio_label(i.width, i.height) for _, _, i in prepared}
            if len(shapes) > 1:
                warnings.append("the carousel mixes shapes (" + ", ".join(sorted(shapes)) +
                                "); Instagram crops every item to the first one's shape")
        if new.cover is not None:
            try:
                info = media.prepare_image(new.cover.path, staging / "cover.jpg", "cover")
            except media.MediaError as exc:
                raise PostError(f"cover {new.cover.original_name}: {exc}") from exc
            warnings += [f"cover: {w}" for w in info.warnings]
            prepared.append(("cover", new.cover, info))
        for _, _, info in prepared:
            make_thumbnail(info)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    options = {"collaborators": collaborators, "ai_label": bool(new.ai_label)}
    if new.kind == "reel":
        options["share_to_feed"] = bool(new.share_to_feed)
        if new.thumb_offset_ms is not None and new.cover is None:
            options["thumb_offset"] = int(new.thumb_offset_ms)
    db = portal.db
    t = now()
    with db.transaction():
        cur = db.execute(
            "INSERT INTO posts (kind, caption, options, status, scheduled_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (new.kind, new.caption if new.kind != "story" else "", json.dumps(options), new.status,
             new.scheduled_at if new.status == "scheduled" else None, t, t))
        post_id = int(cur.lastrowid)
        final = post_dir(portal, post_id)
        final.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(final)
        position = 0
        for role, upload, info in prepared:
            path = final / info.path.name
            position += role == "item"
            db.execute(
                "INSERT INTO post_media (post_id, position, role, media_type, path, original_name, "
                "content_type, alt_text, width, height, duration, size) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, position if role == "item" else 0, role, info.media_type, str(path),
                 upload.original_name, info.content_type,
                 (upload.alt_text or "").strip()[:1000] if info.media_type == "image" else "",
                 info.width, info.height, info.duration, info.size))
    describe = {"draft": "saved as a draft", "scheduled": "scheduled"}[new.status]
    portal.record("post", f"{media.KIND_LABELS[new.kind]} #{post_id} {describe}"
                  + (f" for {portal.format_time(new.scheduled_at)}" if new.status == "scheduled" else ""),
                  link=f"/posts/{post_id}")
    if new.status == "scheduled":
        portal.kick("publish")
    return post_id, warnings


def get_post(db, post_id: int):
    return db.one("SELECT * FROM posts WHERE id = ?", (post_id,))


def post_media(db, post_id: int):
    return db.query("SELECT * FROM post_media WHERE post_id = ? ORDER BY role DESC, position", (post_id,))


def update_post(portal, post_id: int, *, caption: str, collaborators: str, alt_texts: dict[int, str],
                positions: dict[int, int], ai_label: bool, share_to_feed: bool, status: str,
                scheduled_at: int | None) -> None:
    db = portal.db
    post = get_post(db, post_id)
    if post is None:
        raise PostError("post not found")
    if post["status"] not in ("draft", "scheduled", "failed"):
        raise PostError(f"a {post['status']} post can't be edited")
    problems = media.caption_problems(caption) if post["kind"] != "story" else []
    try:
        names = media.parse_collaborators(collaborators) if post["kind"] != "story" else []
    except media.MediaError as exc:
        problems.append(str(exc))
    if problems:
        raise PostError("; ".join(problems))
    validate_schedule(status, scheduled_at)
    options = options_of(post)
    options.update({"collaborators": names, "ai_label": bool(ai_label)})
    if post["kind"] == "reel":
        options["share_to_feed"] = bool(share_to_feed)
    with db.transaction():
        db.execute("UPDATE posts SET caption = ?, options = ?, status = ?, scheduled_at = ?, updated_at = ?, "
                   "last_error = CASE WHEN ? = 'failed' THEN last_error ELSE NULL END, "
                   "attempts = CASE WHEN ? = 'scheduled' THEN 0 ELSE attempts END WHERE id = ?",
                   (caption if post["kind"] != "story" else "", json.dumps(options), status,
                    scheduled_at if status == "scheduled" else None, now(), status, status, post_id))
        for media_id, text in alt_texts.items():
            db.execute("UPDATE post_media SET alt_text = ? WHERE id = ? AND post_id = ? AND media_type = 'image'",
                       (text.strip()[:1000], media_id, post_id))
        if positions:
            order = sorted(positions.items(), key=lambda kv: (kv[1], kv[0]))
            for new_position, (media_id, _) in enumerate(order, start=1):
                db.execute("UPDATE post_media SET position = ? WHERE id = ? AND post_id = ? AND role = 'item'",
                           (new_position, media_id, post_id))
    portal.record("post", f"Post #{post_id} updated ({status}"
                  + (f" for {portal.format_time(scheduled_at)}" if status == "scheduled" else "") + ")",
                  link=f"/posts/{post_id}")
    if status == "scheduled":
        portal.kick("publish")


def delete_post(portal, post_id: int) -> None:
    db = portal.db
    post = get_post(db, post_id)
    if post is None:
        raise PostError("post not found")
    if post["status"] == "publishing":
        raise PostError("it's being published right now - try again in a minute")
    keys = [r["s3_key"] for r in post_media(db, post_id) if r["s3_key"]]
    if keys:
        try:
            portal.storage().delete(keys)
        except StorageError as exc:
            log.warning("couldn't delete bucket files of post %s: %s", post_id, exc)
    db.execute("DELETE FROM posts WHERE id = ?", (post_id,))
    shutil.rmtree(post_dir(portal, post_id), ignore_errors=True)
    portal.record("post", f"Post #{post_id} deleted from the portal"
                  + (" (it stays on Instagram)" if post["status"] == "published" else ""))


# --- publishing ---------------------------------------------------------------------------
def _ai(options: dict) -> dict:
    return {"is_ai_generated": True} if options.get("ai_label") else {}


async def _create_containers(client: InstagramClient, post, items, cover, urls: dict[int, str],
                             sleep=asyncio.sleep) -> dict:
    options = options_of(post)
    collaborators = options.get("collaborators") or []
    caption = post["caption"] or ""
    kind = post["kind"]
    containers: dict = {"children": [], "main": None}
    if kind == "image":
        params = {"image_url": urls[items[0]["id"]], "caption": caption, **_ai(options)}
        if items[0]["alt_text"]:
            params["alt_text"] = items[0]["alt_text"]
        if collaborators:
            params["collaborators"] = collaborators
        containers["main"] = await client.create_container(params)
    elif kind == "reel":
        params = {"media_type": "REELS", "video_url": urls[items[0]["id"]], "caption": caption,
                  "share_to_feed": bool(options.get("share_to_feed", True)), **_ai(options)}
        if cover is not None:
            params["cover_url"] = urls[cover["id"]]
        elif options.get("thumb_offset") is not None:
            params["thumb_offset"] = int(options["thumb_offset"])
        if collaborators:
            params["collaborators"] = collaborators
        containers["main"] = await client.create_container(params)
    elif kind == "story":
        item = items[0]
        key = "image_url" if item["media_type"] == "image" else "video_url"
        containers["main"] = await client.create_container({"media_type": "STORIES", key: urls[item["id"]],
                                                             **_ai(options)})
    elif kind == "carousel":
        for item in items:
            if item["media_type"] == "image":
                params = {"image_url": urls[item["id"]], "is_carousel_item": True}
                if item["alt_text"]:
                    params["alt_text"] = item["alt_text"]
            else:
                params = {"media_type": "VIDEO", "video_url": urls[item["id"]], "is_carousel_item": True}
            containers["children"].append(await client.create_container(params))
        for child in containers["children"]:
            await _wait_ready(client, child, sleep=sleep)
        params = {"media_type": "CAROUSEL", "children": ",".join(containers["children"]),
                  "caption": caption, **_ai(options)}
        if collaborators:
            params["collaborators"] = collaborators
        containers["main"] = await client.create_container(params)
    return containers


_SUBCODE_RE = re.compile(r"\b(22\d{5})\b")


async def _wait_ready(client: InstagramClient, container_id: str, timeout: int = READY_TIMEOUT,
                      sleep=asyncio.sleep) -> str:
    waited = 0
    delay = 3
    while True:
        code, status = await client.container_status(container_id)
        if code in ("FINISHED", "PUBLISHED"):
            return code
        if code == "ERROR":
            match = _SUBCODE_RE.search(status or "")
            subcode = int(match.group(1)) if match else None
            raise PublishError(f"Instagram couldn't process the media: {status or 'no details'}",
                               transient=subcode in TRANSIENT_SUBCODES)
        if code == "EXPIRED":
            raise PublishError("the upload expired before it was published", transient=True)
        if waited >= timeout:
            raise PublishError(f"Instagram was still processing the media after {timeout // 60} minutes",
                               transient=True)
        await sleep(delay)
        waited += delay
        delay = min(15, delay * 2)


async def _publish(client: InstagramClient, creation_id: str, sleep=asyncio.sleep) -> str:
    for attempt in range(5):
        try:
            return await client.publish(creation_id)
        except GraphError as exc:
            if exc.subcode == 2207027 and attempt < 4:  # "not ready for publishing"
                await sleep(15)
                continue
            raise
    raise PublishError("Instagram kept saying the media isn't ready", transient=True)


async def _find_published(client: InstagramClient, post) -> tuple[str | None, str | None]:
    """After an interrupted publish: find the new post among the latest few."""
    caption = (post["caption"] or "").strip()
    try:
        recent = await client.recent_media(limit=5)
    except GraphError:
        return None, None
    for item in recent:
        if (item.get("caption") or "").strip() == caption:
            return str(item.get("id")), item.get("permalink")
    return None, None


def _mark_published(portal, post, media_id: str | None, permalink: str | None) -> None:
    t = now()
    portal.db.execute("UPDATE posts SET status = 'published', ig_media_id = ?, permalink = ?, published_at = ?, "
                      "updated_at = ?, last_error = NULL WHERE id = ?",
                      (media_id, permalink, t, t, post["id"]))
    portal.record("post", f"{media.KIND_LABELS[post['kind']]} #{post['id']} published",
                  link=permalink or f"/posts/{post['id']}")


async def publish_post(portal, post_id: int, sleep=asyncio.sleep) -> str:
    """Publish one post that run_due() has marked 'publishing'. Returns the final status."""
    db = portal.db
    post = get_post(db, post_id)
    rows = post_media(db, post_id)
    items = [r for r in rows if r["role"] == "item"]
    cover = next((r for r in rows if r["role"] == "cover"), None)
    keys: list[str] = []
    published = False
    try:
        client = portal.ig()
        storage = await asyncio.to_thread(portal.storage)
        try:
            usage, total = await client.publishing_limit()
        except GraphError as exc:
            if exc.token_invalid:
                raise
            usage, total = 0, 1
        if usage >= total:
            later = now() + 3600
            db.execute("UPDATE posts SET status = 'scheduled', scheduled_at = ?, attempts = attempts - 1, "
                       "updated_at = ? WHERE id = ?", (later, now(), post_id))
            portal.record("post", f"Post #{post_id}: Instagram's limit of {total} posts a day is used up; "
                                  "trying again in an hour", "warn", f"/posts/{post_id}")
            return "scheduled"

        urls: dict[int, str] = {}
        for row in items + ([cover] if cover is not None else []):
            if not Path(row["path"]).exists():
                raise PublishError(f"the file for {row['original_name']} is missing from the portal")
            key = await asyncio.to_thread(storage.upload, Path(row["path"]), row["content_type"])
            keys.append(key)
            db.execute("UPDATE post_media SET s3_key = ? WHERE id = ?", (key, row["id"]))
            urls[row["id"]] = storage.url_for(key)

        containers = await _create_containers(client, post, items, cover, urls, sleep=sleep)
        db.execute("UPDATE posts SET containers = ? WHERE id = ?", (json.dumps(containers), post_id))
        await _wait_ready(client, containers["main"], sleep=sleep)
        db.execute("UPDATE posts SET publish_requested_at = ? WHERE id = ?", (now(), post_id))
        media_id = await _publish(client, containers["main"], sleep=sleep)
        permalink = None
        try:
            permalink = (await client.media(media_id)).get("permalink")
        except GraphError as exc:
            log.warning("post %s published but its link couldn't be read: %s", post_id, exc)
        _mark_published(portal, post, media_id, permalink)
        published = True
        return "published"
    except Exception as exc:  # noqa: BLE001 - every failure is recorded on the post
        return await _handle_failure(portal, post_id, exc)
    finally:
        if keys:
            try:
                await asyncio.to_thread(portal.storage().delete, keys)
                db.execute("UPDATE post_media SET s3_key = NULL WHERE post_id = ?", (post_id,))
            except StorageError as exc:
                portal.record("storage", f"Post #{post_id}: couldn't delete the temporary files from the "
                                         f"bucket ({exc}); will retry", "warn")
        if published:
            portal.kick("cleanup")


async def _handle_failure(portal, post_id: int, exc: Exception) -> str:
    db = portal.db
    post = get_post(db, post_id)
    if post is None:
        return "deleted"
    # the publish request may have gone through even though we saw an error
    if post["publish_requested_at"] and post["containers"]:
        try:
            client = portal.ig()
            main = json.loads(post["containers"]).get("main")
            code, _ = await client.container_status(main) if main else ("", "")
            if code == "PUBLISHED":
                media_id, permalink = await _find_published(client, post)
                _mark_published(portal, post, media_id, permalink)
                return "published"
        except Exception:  # noqa: BLE001
            pass

    if isinstance(exc, GraphError) and exc.token_invalid:
        await portal.mark_token_invalid(exc)
        transient = False
    elif isinstance(exc, GraphError):
        transient = exc.transient
    elif isinstance(exc, PublishError):
        transient = exc.transient
    elif isinstance(exc, StorageError):
        transient = True  # could be a network hiccup; a settings problem fails after 3 tries
    else:
        transient = False
        log.exception("unexpected error publishing post %s", post_id, exc_info=exc)
    message = str(exc) or type(exc).__name__
    attempts = post["attempts"]
    t = now()
    if transient and attempts < MAX_ATTEMPTS:
        delay = RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]
        db.execute("UPDATE posts SET status = 'scheduled', scheduled_at = ?, last_error = ?, containers = NULL, "
                   "publish_requested_at = NULL, updated_at = ? WHERE id = ?", (t + delay, message, t, post_id))
        portal.record("post", f"Post #{post_id} didn't publish ({message}); retrying in {delay // 60} min",
                      "warn", f"/posts/{post_id}")
        return "scheduled"
    db.execute("UPDATE posts SET status = 'failed', last_error = ?, containers = NULL, publish_requested_at = NULL, "
               "updated_at = ? WHERE id = ?", (message, t, post_id))
    portal.record("post", f"Post #{post_id} failed: {message}", "error", f"/posts/{post_id}")
    await portal.alert(f"post_failed_{post_id}", f"post #{post_id} wasn't published",
                       f"The {media.KIND_LABELS[post['kind']].lower()} scheduled for "
                       f"{portal.format_time(post['scheduled_at'])} couldn't be published.\n\n"
                       f"Reason: {message}\n\nOpen it in the portal to fix it and try again.",
                       link=f"/posts/{post_id}", cooldown_hours=24 * 365)
    return "failed"


async def run_due(portal) -> int:
    """Publish every scheduled post whose time has come. Returns how many were attempted."""
    db = portal.db
    due = db.query("SELECT id FROM posts WHERE status = 'scheduled' AND scheduled_at <= ? "
                   "ORDER BY scheduled_at, id", (now(),))
    done = 0
    for row in due:
        claimed = db.execute("UPDATE posts SET status = 'publishing', attempts = attempts + 1, updated_at = ? "
                             "WHERE id = ? AND status = 'scheduled'", (now(), row["id"])).rowcount
        if claimed:
            await publish_post(portal, row["id"])
            done += 1
    return done


async def recover(portal) -> None:
    """At startup: posts left 'publishing' by a restart are checked and rescheduled."""
    db = portal.db
    for post in db.query("SELECT * FROM posts WHERE status = 'publishing'"):
        if post["publish_requested_at"] and post["containers"]:
            try:
                client = portal.ig()
                main = json.loads(post["containers"]).get("main")
                code, _ = await client.container_status(main)
                if code == "PUBLISHED":
                    media_id, permalink = await _find_published(client, post)
                    _mark_published(portal, post, media_id, permalink)
                    continue
            except Exception as exc:  # noqa: BLE001
                log.warning("couldn't check interrupted post %s: %s", post["id"], exc)
        db.execute("UPDATE posts SET status = 'scheduled', scheduled_at = ?, containers = NULL, "
                   "publish_requested_at = NULL, updated_at = ? WHERE id = ?", (now(), now(), post["id"]))
        portal.record("post", f"Post #{post['id']} was interrupted by a restart; trying again", "warn",
                      f"/posts/{post['id']}")


def cleanup_files(portal) -> int:
    """Delete local copies of published posts after keep_files_days, and stale staging folders."""
    db = portal.db
    keep = portal.settings.get("keep_files_days")
    removed = 0
    for post in db.query("SELECT id FROM posts WHERE status = 'published' AND files_deleted = 0 AND "
                         "published_at < ?", (now() - keep * 86400,)):
        shutil.rmtree(post_dir(portal, post["id"]), ignore_errors=True)
        db.execute("UPDATE posts SET files_deleted = 1 WHERE id = ?", (post["id"],))
        removed += 1
    for folder in ("staging", "incoming"):
        base = portal.config.uploads_dir / folder
        if base.exists():
            for entry in base.iterdir():
                try:
                    if entry.stat().st_mtime < now() - 86400:
                        if entry.is_dir():
                            shutil.rmtree(entry, ignore_errors=True)
                        else:
                            entry.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
    return removed


async def cleanup_bucket(portal) -> int:
    """Retry deleting bucket files that a failed cleanup left behind."""
    db = portal.db
    rows = db.query("SELECT pm.id, pm.s3_key FROM post_media pm JOIN posts p ON p.id = pm.post_id "
                    "WHERE pm.s3_key IS NOT NULL AND p.status != 'publishing'")
    if not rows:
        return 0
    try:
        await asyncio.to_thread(portal.storage().delete, [r["s3_key"] for r in rows])
    except StorageError as exc:
        log.warning("bucket cleanup failed: %s", exc)
        return 0
    db.execute(f"UPDATE post_media SET s3_key = NULL WHERE id IN ({','.join('?' * len(rows))})",
               [r["id"] for r in rows])
    return len(rows)
