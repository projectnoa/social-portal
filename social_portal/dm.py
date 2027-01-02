"""Direct messages: checking the inbox, replying, and the emails about new messages.

Meta can push new messages to a public webhook, but this portal stays on the home network,
so it asks the Conversations API every couple of minutes instead (it allows 2 calls/second).
"""

from __future__ import annotations

import json
import logging
import re

from . import dm_media, threads
from .instagram import GraphError, InstagramClient
from .mailer import MailError
from .timeutil import now, parse_graph_time

log = logging.getLogger("social_portal")

STANDARD_WINDOW = 24 * 3600          # you can reply up to 24 h after their last message
HUMAN_AGENT_WINDOW = 7 * 24 * 3600   # 7 days with the HUMAN_AGENT tag (needs Meta's approval)
REPLY_MAX_BYTES = 1000               # Send API limit per message (UTF-8)
MAX_MESSAGES = 20                    # the API only returns details of the 20 newest per conversation
INITIAL_MESSAGES = 10                # how many recent messages per conversation the first check imports
PREVIEW_CHARS = 200
EMAIL_PICTURES = 6                   # previews embedded in one email


class ReplyError(Exception):
    pass


# --- reply window ----------------------------------------------------------------------
def _dismissed_for(conv):
    return conv["dismissed_for"] if "dismissed_for" in conv.keys() else None


def awaiting_reply(conv) -> bool:
    """Their last message is newer than your last reply (whether or not it was marked as seen)."""
    last_in, last_out = conv["last_inbound_at"], conv["last_outbound_at"]
    return bool(last_in) and (not last_out or last_out < last_in)


def is_dismissed(conv) -> bool:
    """Marked as seen, and they haven't written since."""
    return awaiting_reply(conv) and _dismissed_for(conv) == conv["last_inbound_at"]


def needs_reply(conv) -> bool:
    """Shown as waiting for a reply: unanswered and not marked as seen."""
    return awaiting_reply(conv) and not is_dismissed(conv)


def dismiss(portal, conversation_id: str, via: str = "portal") -> None:
    """Mark as seen: hidden from 'waiting for a reply' until they send a new message."""
    db = portal.db
    conv = db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
    if conv is None or not conv["last_inbound_at"]:
        return
    db.execute("UPDATE conversations SET dismissed_for = last_inbound_at, unread = 0 WHERE id = ?",
               (conversation_id,))
    portal.record("dm", f"Marked @{conv['peer_username'] or 'someone'} as seen"
                        + (" by email" if via == "email" else ""), link=f"/inbox/{conversation_id}")


def undismiss(portal, conversation_id: str) -> None:
    portal.db.execute("UPDATE conversations SET dismissed_for = NULL WHERE id = ?", (conversation_id,))


def reply_window(conv, human_agent: bool, at: int | None = None) -> dict:
    at = at or now()
    last_in = conv["last_inbound_at"]
    if not last_in:
        return {"open": False, "mode": None, "closes_at": None,
                "reason": "Instagram only lets you reply after they message you."}
    standard_end = last_in + STANDARD_WINDOW
    if at < standard_end:
        return {"open": True, "mode": "standard", "closes_at": standard_end, "reason": ""}
    if human_agent and at < last_in + HUMAN_AGENT_WINDOW:
        return {"open": True, "mode": "human_agent", "closes_at": last_in + HUMAN_AGENT_WINDOW, "reason": ""}
    return {"open": False, "mode": None, "closes_at": standard_end,
            "reason": "More than 24 hours have passed since their last message, so Instagram won't "
                      "deliver a reply until they write again."}


def split_message(text: str, limit: int = REPLY_MAX_BYTES) -> list[str]:
    """Split a long reply into parts of at most `limit` UTF-8 bytes, at natural breaks."""
    text = text.strip()
    parts: list[str] = []
    while len(text.encode()) > limit:
        cut = len(text.encode()[:limit].decode("utf-8", "ignore"))
        window = text[:cut]
        best = -1
        for sep in ("\n\n", "\n", ". ", "! ", "? ", " "):
            pos = window.rfind(sep)
            if pos > cut // 3:
                best = pos + len(sep)
                break
        if best <= 0:
            best = cut
        parts.append(text[:best].rstrip())
        text = text[best:].lstrip()
    if text:
        parts.append(text)
    return parts


# --- message contents ------------------------------------------------------------------
def _web_url(value) -> str | None:
    """Only http(s) links are kept - they end up as clickable links in the portal."""
    if isinstance(value, str) and value.lower().startswith(("https://", "http://")):
        return value
    return None


def _is_instagram_page(url: str | None) -> bool:
    """A post/reel page on instagram.com (as opposed to a CDN link to the picture itself)."""
    return bool(url) and url.lower().split("?")[0].startswith(("https://www.instagram.com/", "https://instagram.com/"))


SHARE_TYPES = {"post": "post", "ig_post": "post", "share": "post", "reel": "reel", "ig_reel": "reel",
               "story": "story_mention", "ig_story": "story_mention", "story_mention": "story_mention",
               "image": "image", "video": "video", "audio": "audio", "file": "file"}


def _numeric(value) -> str | None:
    text = str(value or "")
    return text if text.isdigit() else None


def extract_attachments(msg: dict) -> list[dict]:
    """What a message carries besides text: photos, videos, voice messages, files, shared posts
    and reels, and stories. Each item: type, url (original), preview (picture to show), and for
    shared posts title, media_id and permalink when known."""
    found: list[dict] = []
    for item in ((msg.get("attachments") or {}).get("data") or []):
        if not isinstance(item, dict):
            continue
        image, video, audio = item.get("image_data"), item.get("video_data"), item.get("audio_data")
        if isinstance(video, dict) and (video.get("url") or video.get("preview_url")):
            found.append({"type": "video", "url": video.get("url"), "preview": video.get("preview_url")})
        elif isinstance(image, dict) and (image.get("url") or image.get("preview_url")):
            kind = "sticker" if image.get("render_as_sticker") else "image"
            found.append({"type": kind, "url": image.get("animated_gif_url") or image.get("url"),
                          "preview": image.get("preview_url") or image.get("url")})
        elif isinstance(audio, dict) and audio.get("url"):
            found.append({"type": "audio", "url": audio.get("url")})
        else:
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            kind = SHARE_TYPES.get(str(item.get("type") or ""), "file")
            mime = str(item.get("mime_type") or "")
            if kind == "file" and mime.startswith(("image/", "video/", "audio/")):
                kind = mime.split("/")[0]
            url = item.get("file_url") or item.get("url") or payload.get("url")
            if url or payload:
                found.append({"type": kind, "url": url, "name": item.get("name"),
                              "title": payload.get("title"),
                              "media_id": _numeric(payload.get("ig_post_media_id") or payload.get("reel_video_id"))})
    for item in ((msg.get("shares") or {}).get("data") or []):
        if not isinstance(item, dict):
            continue
        url = item.get("link") or item.get("url")
        if not url and not item.get("name") and not _numeric(item.get("id")):
            continue
        kind = SHARE_TYPES.get(str(item.get("type") or "post"), "post")
        if kind in ("image", "video", "audio", "file"):
            kind = "post"
        found.append({"type": "share" if not item.get("type") else kind, "url": url,
                      "title": item.get("name") or item.get("description"), "media_id": _numeric(item.get("id"))})
    story = msg.get("story")
    if isinstance(story, dict):
        for key, kind in (("mention", "story_mention"), ("reply_to", "story_reply")):
            if isinstance(story.get(key), dict):
                found.append({"type": kind, "url": story[key].get("link") or story[key].get("url")})
    if msg.get("is_unsupported"):
        found.append({"type": "unsupported", "url": None})

    result: list[dict] = []
    seen: set[str] = set()
    for item in found:
        item["url"] = _web_url(item.get("url"))
        preview = _web_url(item.get("preview")) or (item["url"] if item["type"] not in ("file", "audio") else None)
        if _is_instagram_page(item["url"]):
            item["permalink"], preview = item["url"], None
        item["preview"] = preview
        key = item["url"] or item.get("media_id") or ""
        if key and key in seen:
            continue  # the same post listed as attachment and as share
        seen.add(key)
        result.append({k: v for k, v in item.items() if v not in (None, "") or k == "url"})
    return result


ATTACHMENT_LABELS = {
    "image": "photo", "video": "video", "audio": "voice message", "file": "file", "sticker": "sticker",
    "share": "shared post", "post": "shared post", "reel": "shared reel",
    "story_mention": "mentioned you in their story", "story_reply": "replied to your story",
    "unsupported": "something the API can't show (open Instagram on a computer to see it)",
}
BADGES = {"image": "Photo", "video": "Video", "audio": "Voice message", "file": "File", "sticker": "Sticker",
          "share": "Post", "post": "Post", "reel": "Reel", "story_mention": "Story mention",
          "story_reply": "Story reply", "unsupported": "Not available"}


def snippet(text: str, attachments: list[dict], length: int = 120) -> str:
    if text:
        one_line = re.sub(r"\s+", " ", text).strip()
        return one_line if len(one_line) <= length else one_line[: length - 1] + "…"
    if attachments:
        return "[" + ", ".join(ATTACHMENT_LABELS.get(a["type"], a["type"]) for a in attachments) + "]"
    return "[empty message]"


# --- checking the inbox -----------------------------------------------------------------
def _is_me(person: dict | None, my_id: str, my_username: str) -> bool:
    if not isinstance(person, dict):
        return False
    if my_id and str(person.get("id")) == my_id:
        return True
    name = (person.get("username") or "").lower()
    return bool(my_username) and name == my_username.lower()


async def poll(portal) -> int:
    """Fetch new messages. Returns how many new incoming messages were stored."""
    db, settings = portal.db, portal.settings
    client: InstagramClient = portal.ig()
    my_id, my_username = settings.get("ig_user_id"), settings.get("ig_username")
    if not my_id or not my_username:
        info = await client.me()
        my_id = str(info.get("user_id") or info.get("id") or "")
        my_username = info.get("username", "")
        settings.update({"ig_user_id": my_id, "ig_username": my_username})
    initial = not settings.get("dm_initial_sync_done")

    conversations: list[dict] = []
    after = None
    for _page in range(4):
        batch, after = await client.conversations(limit=25, after=after)
        conversations.extend(batch)
        if not after or not batch or initial:
            break
        oldest = batch[-1]
        known = db.scalar("SELECT updated_time FROM conversations WHERE id = ?", (oldest.get("id"),))
        if known and parse_graph_time(oldest.get("updated_time")) <= known:
            break

    new_inbound = 0
    for conv in conversations:
        conv_id = str(conv.get("id") or "")
        if not conv_id:
            continue
        updated = parse_graph_time(conv.get("updated_time"))
        stored = db.scalar("SELECT updated_time FROM conversations WHERE id = ?", (conv_id,))
        if stored is not None and updated and updated <= stored:
            continue
        new_inbound += await _sync_conversation(portal, client, conv_id, updated, my_id, my_username, initial)

    await dm_media.cache_pending(portal)
    t = now()
    if initial:
        settings.set("dm_initial_sync_done", True)
        portal.record("dm", f"First inbox check: imported {len(conversations)} recent conversation(s). "
                            "From now on new messages are emailed to you.")
    settings.update({"dm_last_poll_at": t, "dm_last_ok_at": t})
    return new_inbound


async def _sync_conversation(portal, client: InstagramClient, conv_id: str, updated: int,
                             my_id: str, my_username: str, initial: bool) -> int:
    db = portal.db
    listing = await client.conversation_messages(conv_id)
    listing = listing[: INITIAL_MESSAGES if initial else MAX_MESSAGES]
    ids = [str(m.get("id")) for m in listing if m.get("id")]
    if ids:
        marks = ",".join("?" * len(ids))
        known = {r[0] for r in db.query(f"SELECT id FROM messages WHERE id IN ({marks})", ids)}
    else:
        known = set()
    if db.one("SELECT 1 FROM conversations WHERE id = ?", (conv_id,)) is None:
        db.execute("INSERT INTO conversations (id, updated_time) VALUES (?, 0)", (conv_id,))

    new_inbound = 0
    for message_id in reversed([i for i in ids if i not in known]):  # oldest first
        try:
            msg = await client.message(message_id)
        except GraphError as exc:
            if exc.code == 100 and "delet" in exc.message.lower():
                continue  # unsent, or older than the 20 newest
            raise
        sender = msg.get("from") or {}
        outgoing = _is_me(sender, my_id, my_username)
        recipients = ((msg.get("to") or {}).get("data")) or []
        peer = (recipients[0] if recipients else {}) if outgoing else sender
        text = msg.get("message") or ""
        attachments = extract_attachments(msg)
        created = parse_graph_time(msg.get("created_time")) or now()

        if outgoing and _matches_portal_reply(db, conv_id, text, created):
            continue  # a reply sent from the portal, already stored under the Send API's id
        with db.transaction():
            db.execute(
                "INSERT OR IGNORE INTO messages (id, conversation_id, direction, sender_id, sender_username, "
                "text, attachments, created_at, detected_at, notified, source, media_state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'instagram', ?)",
                (message_id, conv_id, "out" if outgoing else "in", str(sender.get("id") or ""),
                 sender.get("username") or "", text, json.dumps(attachments), created, now(),
                 1 if outgoing else (2 if initial else 0),
                 "pending" if dm_media.needs_caching(attachments) else None),
            )
            column = "last_outbound_at" if outgoing else "last_inbound_at"
            db.execute(
                f"UPDATE conversations SET {column} = MAX(COALESCE({column}, 0), ?), "
                "peer_id = COALESCE(?, peer_id), peer_username = COALESCE(?, peer_username), "
                "last_message_at = MAX(COALESCE(last_message_at, 0), ?), "
                "last_snippet = CASE WHEN ? >= COALESCE(last_message_at, 0) THEN ? ELSE last_snippet END, "
                "unread = unread + ? WHERE id = ?",
                (created, str(peer.get("id")) if peer.get("id") else None, peer.get("username") or None,
                 created, created, ("You: " if outgoing else "") + snippet(text, attachments),
                 0 if (outgoing or initial) else 1, conv_id),
            )
        if not outgoing and not initial:
            new_inbound += 1
            who = peer.get("username") or "someone"
            portal.record("dm", f"New message from @{who}: {snippet(text, attachments, 80)}",
                          link=f"/inbox/{conv_id}")
        if outgoing:
            # replied from somewhere else: stop reminding
            db.execute("UPDATE conversations SET unread = 0 WHERE id = ? AND last_outbound_at >= last_inbound_at",
                       (conv_id,))

    latest = db.scalar("SELECT MAX(created_at) FROM messages WHERE conversation_id = ?", (conv_id,)) or 0
    db.execute("UPDATE conversations SET updated_time = ? WHERE id = ?", (max(updated, latest), conv_id))
    return new_inbound


def _matches_portal_reply(db, conv_id: str, text: str, created: int) -> bool:
    row = db.one(
        "SELECT id FROM messages WHERE conversation_id = ? AND source IN ('portal', 'email') AND direction = 'out' "
        "AND text = ? AND ABS(created_at - ?) < 900", (conv_id, text, created))
    return row is not None


# --- replying -----------------------------------------------------------------------------
async def send_reply(portal, conversation_id: str, text: str, via: str = "portal") -> int:
    db, settings = portal.db, portal.settings
    conv = db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
    if conv is None:
        raise ReplyError("conversation not found")
    if not conv["peer_id"]:
        raise ReplyError("don't know who to send this to yet - wait for the next inbox check")
    text = (text or "").strip()
    if not text:
        raise ReplyError("the reply is empty")
    window = reply_window(conv, settings.get("human_agent"))
    if not window["open"]:
        raise ReplyError(window["reason"])
    client: InstagramClient = portal.ig()
    parts = split_message(text)
    sent = 0
    for part in parts:
        try:
            message_id = await client.send_text(conv["peer_id"], part,
                                                human_agent=window["mode"] == "human_agent")
        except GraphError as exc:
            if exc.token_invalid:
                await portal.mark_token_invalid(exc)
            done = f" ({sent} of {len(parts)} parts were sent)" if sent else ""
            portal.record("dm", f"Reply to @{conv['peer_username']} failed: {exc}{done}", "error",
                          f"/inbox/{conversation_id}")
            raise ReplyError(f"Instagram didn't accept the reply: {exc}{done}") from exc
        t = now()
        with db.transaction():
            db.execute(
                "INSERT OR IGNORE INTO messages (id, conversation_id, direction, sender_id, sender_username, "
                "text, attachments, created_at, detected_at, notified, source) "
                "VALUES (?, ?, 'out', ?, ?, ?, '[]', ?, ?, 1, ?)",
                (message_id or f"portal-{t}-{sent}", conversation_id, settings.get("ig_user_id"),
                 settings.get("ig_username"), part, t, t, "email" if via == "email" else "portal"),
            )
            db.execute("UPDATE conversations SET last_outbound_at = ?, last_message_at = ?, last_snippet = ?, "
                       "unread = 0 WHERE id = ?", (t, t, "You: " + snippet(part, []), conversation_id))
        sent += 1
    portal.record("dm", f"Replied to @{conv['peer_username']}" + (" by email" if via == "email" else "")
                        + (f" in {sent} parts" if sent > 1 else ""), link=f"/inbox/{conversation_id}")
    return sent


def mark_read(db, conversation_id: str) -> None:
    db.execute("UPDATE conversations SET unread = 0 WHERE id = ?", (conversation_id,))


# --- emails ---------------------------------------------------------------------------------
def _preview(text: str, mode: str) -> str:
    if mode == "none":
        return ""
    if mode == "preview" and len(text) > PREVIEW_CHARS:
        return text[: PREVIEW_CHARS - 1].rstrip() + "…"
    return text


async def send_new_message_emails(portal) -> int:
    """Email about messages found since the last email. Returns how many were included."""
    db, settings = portal.db, portal.settings
    waiting = db.query("SELECT rowid, * FROM messages WHERE notified = 0 AND direction = 'in' ORDER BY created_at")
    if not waiting:
        return 0
    if not settings.get("notify_new_dm") or not portal.email_configured():
        db.execute("UPDATE messages SET notified = 2 WHERE notified = 0")
        return 0
    oldest_detected = min(m["detected_at"] for m in waiting)
    if now() - oldest_detected < settings.get("notify_delay") or portal.email_backoff():
        return 0

    mode = settings.get("notify_content")
    human_agent = settings.get("human_agent")
    groups: dict[str, dict] = {}
    for m in waiting:
        conv = db.one("SELECT * FROM conversations WHERE id = ?", (m["conversation_id"],))
        group = groups.setdefault(m["conversation_id"], {
            "username": (conv["peer_username"] if conv else None) or m["sender_username"] or "someone",
            "messages": [], "ids": [], "url": portal.link(f"/inbox/{m['conversation_id']}"),
            "closes_at": reply_window(conv, human_agent)["closes_at"] if conv else None, "images": [],
        })
        attachments = json.loads(m["attachments"] or "[]")
        group["ids"].append(m["id"])
        group["messages"].append({
            "at": m["created_at"], "text": _preview(m["text"], mode),
            "extra": snippet("", attachments) if attachments else "",
            "shared": _email_items(portal, m, attachments, group["images"], mode),
        })
    emailed = 0
    for conversation_id, group in groups.items():
        # one email per conversation, with a fixed subject so mail apps keep it in one thread
        try:
            await portal.send_email(f"Instagram DM from @{group['username']}", "new_messages",
                                    headers=threads.thread_headers(portal, conversation_id),
                                    images=group["images"], groups=[group], count=len(group["messages"]),
                                    mode=mode, **threads.email_context(portal, conversation_id))
        except MailError:
            break
        db.execute(f"UPDATE messages SET notified = 1 WHERE id IN ({','.join('?' * len(group['ids']))})",
                   group["ids"])
        emailed += len(group["ids"])
    return emailed


def _email_items(portal, message, attachments: list[dict], images: list, mode: str) -> list[dict]:
    """Shared items for the email: a label, a link that works outside the home network when
    there is one, and a picture (embedded in the email) unless previews are turned off."""
    pictures = dict(dm_media.inline_images(portal, attachments, EMAIL_PICTURES - len(images))) \
        if mode != "none" else {}
    items = []
    for index, item in enumerate(attachments):
        entry = {"label": BADGES.get(item.get("type"), "Item"), "title": item.get("title") or "",
                 "link": item.get("permalink") or item.get("url"),
                 "link_label": "Open on Instagram" if item.get("permalink") else "Open the original",
                 "cid": None}
        if index in pictures:
            entry["cid"] = f"dm{message['rowid']}x{index}"
            images.append((entry["cid"], pictures[index]))
        items.append(entry)
    return items


async def send_reminders(portal) -> int:
    """Remind about unanswered conversations whose reply window is about to close."""
    db, settings = portal.db, portal.settings
    hours = settings.get("reminder_hours")
    if not hours or not portal.email_configured() or portal.email_backoff():
        return 0
    human_agent = settings.get("human_agent")
    t = now()
    sent = 0
    rows = db.query("SELECT * FROM conversations WHERE last_inbound_at IS NOT NULL AND "
                    "(last_outbound_at IS NULL OR last_outbound_at < last_inbound_at) AND "
                    "(dismissed_for IS NULL OR dismissed_for != last_inbound_at) AND "
                    "(reminder_sent_for IS NULL OR reminder_sent_for != last_inbound_at)")
    for conv in rows:
        window = reply_window(conv, human_agent, t)
        if not window["open"] or window["closes_at"] - t > hours * 3600:
            continue
        last = db.one("SELECT * FROM messages WHERE conversation_id = ? AND direction = 'in' "
                      "ORDER BY created_at DESC LIMIT 1", (conv["id"],))
        text = _preview(last["text"], settings.get("notify_content")) if last else ""
        who = conv["peer_username"] or "someone"
        try:
            await portal.send_email(
                f"Reply to @{who} before {portal.format_time(window['closes_at'], '%H:%M')}", "reminder",
                headers=threads.thread_headers(portal, conv["id"]),
                username_from=who, text=text, closes_at=window["closes_at"],
                url=portal.link(f"/inbox/{conv['id']}"), last_at=conv["last_inbound_at"],
                **threads.email_context(portal, conv["id"]))
        except MailError:
            break
        db.execute("UPDATE conversations SET reminder_sent_for = ? WHERE id = ?",
                   (conv["last_inbound_at"], conv["id"]))
        sent += 1
    return sent
