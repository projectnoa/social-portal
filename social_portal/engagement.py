"""Likes and comments on your posts.

Every half hour the portal reads the like and comment counts of your newest posts (one API
call) and, for posts whose comment count changed, the comments themselves. New comments and
new likes go to the activity log; the summary email adds them up.

The API only gives like *counts* - never who liked. Reading comment text and usernames needs
the instagram_manage_comments permission (instagram_business_manage_comments for Instagram
login tokens); without it the portal still follows the comment counts.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from . import cdn
from .instagram import GraphError
from .timeutil import fmt, local, now, parse_graph_time

log = logging.getLogger("social_portal")

TRACK_POSTS = 25               # the newest posts that are followed
CHECK_EVERY = 30 * 60
LIKES_LOG_EVERY = 3 * 3600     # new likes are added up into one activity entry at most this often
PERMISSION_RETRY = 24 * 3600   # ask for comments again this long after a permission error
ONE_BY_ONE = 5                 # more new comments than this on one post become one summary entry
THUMBS_PER_RUN = 10
PERMISSION_CODES = frozenset({3, 10, 200})
COMMENT_MAX = 2200
PERMISSION_HINT = ("the access token lacks the instagram_manage_comments permission - see \"Likes and comments\" "
                   "in docs/meta-setup.md")


class CommentError(Exception):
    pass


def thumbs_dir(portal) -> Path:
    return portal.config.data_dir / "post-thumbs"


def short(text: str | None, length: int = 60) -> str:
    one_line = re.sub(r"\s+", " ", text or "").strip()
    if not one_line:
        return "(no caption)"
    return one_line if len(one_line) <= length else one_line[: length - 1] + "…"


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _post_label(row) -> str:
    return f"\"{short(row['caption'], 40)}\""


def link_for(portal, media_id: str, comment_id: str | None = None) -> str:
    return f"/engagement/{media_id}" + (f"#c{comment_id}" if comment_id else "")


def comments_allowed(portal) -> bool:
    s = portal.settings
    if s.get("engagement_comments") != "no_permission":
        return True
    return now() - s.get("engagement_comments_checked_at") >= PERMISSION_RETRY


def _is_permission_error(exc: GraphError) -> bool:
    text = exc.message.lower()
    return exc.code in PERMISSION_CODES or "permission" in text or exc.status == 403


async def check(portal) -> dict:
    """Read counts and new comments. Returns {'likes': new likes logged, 'comments': new comments}."""
    db, s = portal.db, portal.settings
    client = portal.ig()
    items = await client.media_with_counts(TRACK_POSTS)
    t = now()
    day = fmt(t, portal.tz, "%Y-%m-%d")
    if not s.get("engagement_started_at"):
        s.set("engagement_started_at", t)
        portal.record("comments", f"Started following likes and comments on your {len(items)} newest posts")
    started = s.get("engagement_started_at")
    my_name = (s.get("ig_username") or "").lower()
    new_comments = 0
    for item in items:
        media_id = str(item["id"])
        if not str(item.get("permalink") or "").startswith("https://"):
            item["permalink"] = None            # only real links end up in pages and emails
        likes, comments = _int(item.get("like_count")), _int(item.get("comments_count"))
        picture = item.get("thumbnail_url") or (item.get("media_url") if item.get("media_type") != "VIDEO" else None)
        row = db.one("SELECT * FROM ig_media WHERE id = ?", (media_id,))
        if not picture and item.get("media_type") == "CAROUSEL_ALBUM" and (row is None or not row["thumb"]):
            picture = await _carousel_picture(client, media_id)
        if row is None:
            db.execute("INSERT INTO ig_media (id, caption, media_type, product_type, permalink, posted_at, like_count, "
                       "comments_count, likes_logged, picture_url, first_seen_at, updated_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (media_id, item.get("caption") or "", item.get("media_type"), item.get("media_product_type"),
                        item.get("permalink"), parse_graph_time(item.get("timestamp")) or t, likes, comments,
                        # likes before the post was followed aren't "new" - unless it's a new post
                        0 if (parse_graph_time(item.get("timestamp")) or 0) >= started else likes,
                        picture, t, t))
        else:
            db.execute("UPDATE ig_media SET caption = ?, permalink = COALESCE(?, permalink), like_count = ?, "
                       "comments_count = ?, picture_url = COALESCE(?, picture_url), updated_at = ? WHERE id = ?",
                       (item.get("caption") or "", item.get("permalink"), likes, comments, picture, t, media_id))
        db.execute("INSERT INTO media_daily (media_id, day, like_count, comments_count) VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(media_id, day) DO UPDATE SET like_count = excluded.like_count, "
                   "comments_count = excluded.comments_count", (media_id, day, likes, comments))
        row = db.one("SELECT * FROM ig_media WHERE id = ?", (media_id,))
        if comments is not None and comments != row["comments_seen"] and (comments or row["comments_seen"]):
            new_comments += await _read_comments(portal, client, row, started, my_name)
    logged = _log_likes(portal)
    await _keep_thumbnails(portal)
    s.update({"engagement_last_ok_at": t, "engagement_last_error": ""})
    return {"likes": logged, "comments": new_comments}


async def _carousel_picture(client, media_id: str) -> str | None:
    try:
        child = await client.first_child(media_id)
    except GraphError as exc:
        if exc.token_invalid:
            raise
        return None
    return child.get("thumbnail_url") or (child.get("media_url") if child.get("media_type") != "VIDEO" else None)


async def _read_comments(portal, client, row, started: int, my_name: str) -> int:
    db, s = portal.db, portal.settings
    media_id, count = row["id"], row["comments_count"]
    if not comments_allowed(portal):
        return _count_only(portal, row)
    try:
        found = await client.comments(media_id)
    except GraphError as exc:
        if exc.token_invalid:
            raise
        if not _is_permission_error(exc):
            log.warning("couldn't read the comments on %s: %s", media_id, exc)
            return 0
        if s.get("engagement_comments") != "no_permission":
            portal.record("comments", "Comment text can't be read: the access token lacks the "
                                      "instagram_manage_comments permission (see docs/meta-setup.md). "
                                      "Comment counts are still followed.", "warn", "/engagement")
        s.update({"engagement_comments": "no_permission", "engagement_comments_checked_at": now()})
        return _count_only(portal, row)
    if s.get("engagement_comments") != "ok":
        s.update({"engagement_comments": "ok", "engagement_comments_checked_at": now()})
    t = now()
    fresh = []
    for c in found:
        created = parse_graph_time(c.get("timestamp")) or t
        username = c.get("username") or ""
        mine = bool(my_name) and username.lower() == my_name
        initial = created < started
        inserted = db.execute(
            "INSERT OR IGNORE INTO comments (id, media_id, parent_id, username, text, created_at, detected_at, "
            "like_count, hidden, mine, initial) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(c["id"]), media_id, c.get("parent_id"), username, c.get("text") or "", created, t,
             _int(c.get("like_count")), 1 if c.get("hidden") else 0, 1 if mine else 0, 1 if initial else 0)).rowcount
        if not inserted:
            db.execute("UPDATE comments SET like_count = ?, hidden = ? WHERE id = ?",
                       (_int(c.get("like_count")), 1 if c.get("hidden") else 0, str(c["id"])))
        elif not mine and not initial:
            fresh.append(c)
    db.execute("UPDATE ig_media SET comments_seen = ? WHERE id = ?", (count, media_id))
    fresh.sort(key=lambda c: c.get("timestamp") or "")
    label = _post_label(row)
    if len(fresh) > ONE_BY_ONE:
        names = ", ".join(dict.fromkeys(f"@{c.get('username') or '?'}" for c in fresh))
        portal.record("comments", f"{len(fresh)} new comments on {label}: {short(names, 120)}",
                      link=link_for(portal, media_id))
    else:
        for c in fresh:
            kind = "replied" if c.get("parent_id") else "commented"
            portal.record("comments", f"@{c.get('username') or 'someone'} {kind} on {label}: "
                                      f"{short(c.get('text'), 140)}", link=link_for(portal, media_id, str(c["id"])))
    return len(fresh)


def _count_only(portal, row) -> int:
    """Without the comments permission: report changes in the comment count."""
    before, count = row["comments_seen"], row["comments_count"]
    portal.db.execute("UPDATE ig_media SET comments_seen = ? WHERE id = ?", (count, row["id"]))
    started = portal.settings.get("engagement_started_at")
    if before is None:
        before = 0 if (row["posted_at"] or 0) >= started else count
    gained = (count or 0) - (before or 0)
    if gained > 0:
        portal.record("comments", f"{gained} new comment{'s' if gained != 1 else ''} on {_post_label(row)} "
                                  f"({count} in all)", link=link_for(portal, row["id"]))
    return max(gained, 0)


def _log_likes(portal) -> int:
    """One activity entry with the likes gained since the last one, at most every few hours."""
    db, s = portal.db, portal.settings
    if now() - s.get("engagement_likes_logged_at") < LIKES_LOG_EVERY:
        return 0
    rows = db.query("SELECT * FROM ig_media WHERE like_count IS NOT NULL AND likes_logged IS NOT NULL "
                    "AND like_count != likes_logged")
    gains = sorted(((r["like_count"] - r["likes_logged"], r) for r in rows), key=lambda g: -g[0])
    total = sum(g for g, _ in gains if g > 0)
    for _, r in gains:
        db.execute("UPDATE ig_media SET likes_logged = like_count WHERE id = ?", (r["id"],))
    if total <= 0:
        return 0
    positive = [(g, r) for g, r in gains if g > 0]
    parts = [f"+{g} on {_post_label(r)} ({r['like_count']})" for g, r in positive[:3]]
    more = f" and {len(positive) - 3} more posts" if len(positive) > 3 else ""
    link = link_for(portal, positive[0][1]["id"]) if len(positive) == 1 else "/engagement"
    portal.record("likes", f"{total} new like{'s' if total != 1 else ''}: " + ", ".join(parts) + more, link=link)
    s.set("engagement_likes_logged_at", now())
    return total


async def _keep_thumbnails(portal) -> None:
    """A small picture of each followed post (Instagram's links expire)."""
    rows = portal.db.query("SELECT id, picture_url FROM ig_media WHERE thumb IS NULL AND picture_url IS NOT NULL "
                           "ORDER BY posted_at DESC LIMIT ?", (THUMBS_PER_RUN,))
    if not rows:
        return
    folder = thumbs_dir(portal)
    folder.mkdir(parents=True, exist_ok=True)
    async with cdn.client(portal.http_transport) as http:
        for row in rows:
            name = re.sub(r"\D", "", row["id"]) or "x"
            try:
                path, _ = await cdn.download(http, row["picture_url"], folder / f"{name}.src", 30 * 1024 * 1024)
            except cdn.FetchError as exc:
                if exc.permanent:
                    portal.db.execute("UPDATE ig_media SET picture_url = NULL WHERE id = ?", (row["id"],))
                continue
            thumb = folder / f"{name}.jpg"
            ok = await asyncio.to_thread(cdn.make_thumb, path, thumb, 480)
            path.unlink(missing_ok=True)
            if ok:
                portal.db.execute("UPDATE ig_media SET thumb = ? WHERE id = ?", (thumb.name, row["id"]))


def thumb_file(portal, media_id: str) -> Path | None:
    name = portal.db.scalar("SELECT thumb FROM ig_media WHERE id = ?", (media_id,))
    if not name or "/" in name:
        return None
    path = thumbs_dir(portal) / name
    return path if path.is_file() else None


# --- answering ---------------------------------------------------------------------------------
def _clean(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        raise CommentError("the comment is empty")
    if len(text) > COMMENT_MAX:
        raise CommentError(f"the comment is {len(text)} characters; Instagram allows {COMMENT_MAX}")
    return text


async def _call(portal, action, what: str, link: str):
    try:
        return await action
    except GraphError as exc:
        if exc.token_invalid:
            await portal.mark_token_invalid(exc)
        detail = PERMISSION_HINT if _is_permission_error(exc) and not exc.token_invalid else str(exc)
        if _is_permission_error(exc) and not exc.token_invalid:
            portal.settings.update({"engagement_comments": "no_permission", "engagement_comments_checked_at": now()})
        portal.record("comments", f"{what} failed: {detail}", "error", link)
        raise CommentError(f"Instagram didn't accept it: {detail}") from exc


def _store_mine(portal, comment_id: str, media_id: str, parent_id: str | None, text: str) -> None:
    t = now()
    portal.db.execute(
        "INSERT OR IGNORE INTO comments (id, media_id, parent_id, username, text, created_at, detected_at, mine) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
        (comment_id or f"portal-{t}-{media_id}", media_id, parent_id, portal.settings.get("ig_username"), text, t, t))


async def reply(portal, comment_id: str, text: str) -> str:
    """Answer a comment. A reply to a reply goes to its top-level comment, as in the app."""
    db = portal.db
    row = db.one("SELECT c.*, m.caption FROM comments c JOIN ig_media m ON m.id = c.media_id WHERE c.id = ?",
                 (comment_id,))
    if row is None:
        raise CommentError("that comment isn't in the portal")
    top = db.one("SELECT * FROM comments WHERE id = ?", (row["parent_id"],)) if row["parent_id"] else row
    top_id = top["id"] if top is not None else row["parent_id"]
    if top is not None and top["hidden"]:
        raise CommentError("Instagram doesn't allow replies to a hidden comment - unhide it first")
    text = _clean(text)
    who = row["username"] or "someone"
    link = link_for(portal, row["media_id"], top_id)
    new_id = await _call(portal, portal.ig().reply_to_comment(top_id, text), f"Reply to @{who}", link)
    _store_mine(portal, new_id, row["media_id"], top_id, text)
    portal.record("comments", f"Replied to @{who} on \"{short(row['caption'], 40)}\": {short(text, 100)}", link=link)
    return new_id


async def add_comment(portal, media_id: str, text: str) -> str:
    """A new top-level comment on one of your posts."""
    media = portal.db.one("SELECT * FROM ig_media WHERE id = ?", (media_id,))
    if media is None:
        raise CommentError("the portal doesn't follow that post")
    text = _clean(text)
    link = link_for(portal, media_id)
    new_id = await _call(portal, portal.ig().comment_on_media(media_id, text), "Commenting", link)
    _store_mine(portal, new_id, media_id, None, text)
    portal.record("comments", f"Commented on {_post_label(media)}: {short(text, 100)}", link=link)
    return new_id


async def set_hidden(portal, comment_id: str, hide: bool) -> None:
    """Hide a comment from everyone but its writer (and you), or show it again."""
    row = portal.db.one("SELECT c.*, m.caption FROM comments c JOIN ig_media m ON m.id = c.media_id WHERE c.id = ?",
                        (comment_id,))
    if row is None:
        raise CommentError("that comment isn't in the portal")
    if row["mine"]:
        raise CommentError("your own comments can't be hidden")
    link = link_for(portal, row["media_id"], comment_id)
    what = "Hiding a comment" if hide else "Showing a comment again"
    await _call(portal, portal.ig().hide_comment(comment_id, hide), what, link)
    portal.db.execute("UPDATE comments SET hidden = ? WHERE id = ?", (1 if hide else 0, comment_id))
    verb = "Hid" if hide else "Unhid"
    portal.record("comments", f"{verb} a comment by @{row['username'] or 'someone'} on \"{short(row['caption'], 40)}\"",
                  link=link)


# --- summaries ---------------------------------------------------------------------------------
def _day(ts: int, tz) -> str:
    return local(ts, tz).strftime("%Y-%m-%d")


def _baseline(db, media, start_day: str, start: int, column: str) -> int:
    before = db.scalar(f"SELECT {column} FROM media_daily WHERE media_id = ? AND day < ? AND {column} IS NOT NULL "
                       "ORDER BY day DESC LIMIT 1", (media["id"], start_day))
    if before is not None:
        return before
    if (media["posted_at"] or 0) >= start:
        return 0
    first = db.scalar(f"SELECT {column} FROM media_daily WHERE media_id = ? AND {column} IS NOT NULL "
                      "ORDER BY day LIMIT 1", (media["id"],))
    return first or 0


def summary(portal, start: int, end: int) -> dict | None:
    """Likes and comments between start and end, or None when nothing is followed yet."""
    db, s = portal.db, portal.settings
    if not s.get("engagement_started_at"):
        return None
    start_day, end_day = _day(start, portal.tz), _day(end, portal.tz)
    posts, likes_total, counted_comments = [], 0, 0
    for media in db.query("SELECT * FROM ig_media ORDER BY posted_at DESC"):
        at_end = db.one("SELECT like_count, comments_count FROM media_daily WHERE media_id = ? AND day <= ? "
                        "ORDER BY day DESC LIMIT 1", (media["id"], end_day))
        if at_end is None:
            continue
        likes = (at_end["like_count"] or 0) - _baseline(db, media, start_day, start, "like_count")
        comments = (at_end["comments_count"] or 0) - _baseline(db, media, start_day, start, "comments_count")
        likes_total += max(likes, 0)
        counted_comments += max(comments, 0)
        if likes > 0 or comments > 0:
            posts.append({"caption": short(media["caption"], 70), "permalink": media["permalink"],
                          "likes": max(likes, 0), "comments": max(comments, 0),
                          "total_likes": at_end["like_count"], "url": portal.link(link_for(portal, media["id"]))})
    posts.sort(key=lambda p: (-p["likes"], -p["comments"]))
    readable = s.get("engagement_comments") == "ok"
    latest = []
    if readable:
        for c in db.query("SELECT c.*, m.caption, m.permalink FROM comments c JOIN ig_media m ON m.id = c.media_id "
                          "WHERE c.mine = 0 AND c.initial = 0 AND c.created_at BETWEEN ? AND ? "
                          "ORDER BY c.created_at DESC LIMIT 8", (start, end)):
            latest.append({"username": c["username"] or "someone", "text": short(c["text"], 200),
                           "caption": short(c["caption"], 40), "at": c["created_at"], "permalink": c["permalink"],
                           "reply": bool(c["parent_id"]),
                           "reply_url": portal.link(link_for(portal, c["media_id"], c["parent_id"] or c["id"]))})
        counted_comments = db.scalar("SELECT COUNT(*) FROM comments WHERE mine = 0 AND initial = 0 "
                                     "AND created_at BETWEEN ? AND ?", (start, end)) or counted_comments
    return {"likes": likes_total, "comments": counted_comments, "posts": posts[:5], "latest": latest,
            "readable": readable, "permission_missing": s.get("engagement_comments") == "no_permission",
            "since": s.get("engagement_started_at"),
            "page_url": portal.link("/engagement")}
