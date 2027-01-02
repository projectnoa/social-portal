"""The periodic summary email (daily / weekly / every two weeks / monthly)."""

from __future__ import annotations

from datetime import datetime

from . import engagement
from .activity import recent
from .dm import needs_reply, reply_window
from .mailer import MailError
from .media import KIND_LABELS
from .timeutil import add_days_local, local, now

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
FREQUENCY_LABELS = {"off": "Off", "daily": "Every day", "weekly": "Every week",
                    "biweekly": "Every two weeks", "monthly": "Every month"}


def _at_hour(day: datetime, hour: int) -> datetime:
    return day.replace(hour=hour, minute=0, second=0, microsecond=0)


def _month_slot(year: int, month: int, monthday: int, hour: int, tz) -> datetime:
    return datetime(year, month, monthday, hour, 0, 0, tzinfo=tz)


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def latest_slot(freq: str, weekday: int, monthday: int, hour: int, at: int, tz) -> int | None:
    """The most recent scheduled time at or before `at`."""
    current = local(at, tz)
    today = _at_hour(current, hour)
    if freq == "daily":
        slot = today if today <= current else add_days_local(today, -1)
    elif freq in ("weekly", "biweekly"):
        slot = add_days_local(today, -((current.weekday() - weekday) % 7))
        if slot > current:
            slot = add_days_local(slot, -7)
    elif freq == "monthly":
        slot = _month_slot(current.year, current.month, monthday, hour, tz)
        if slot > current:
            y, m = _shift_month(current.year, current.month, -1)
            slot = _month_slot(y, m, monthday, hour, tz)
    else:
        return None
    return int(slot.timestamp())


def next_slot(freq: str, weekday: int, monthday: int, hour: int, at: int, last_sent: int, tz) -> int | None:
    """When the next summary goes out."""
    current = local(at, tz)
    today = _at_hour(current, hour)
    if freq == "daily":
        slot = today if today > current else add_days_local(today, 1)
    elif freq in ("weekly", "biweekly"):
        slot = add_days_local(today, (weekday - current.weekday()) % 7)
        if slot <= current:
            slot = add_days_local(slot, 7)
        if freq == "biweekly":
            while int(slot.timestamp()) < last_sent + 13 * 86400:
                slot = add_days_local(slot, 7)
    elif freq == "monthly":
        slot = _month_slot(current.year, current.month, monthday, hour, tz)
        if slot <= current:
            y, m = _shift_month(current.year, current.month, 1)
            slot = _month_slot(y, m, monthday, hour, tz)
    else:
        return None
    return int(slot.timestamp())


def schedule_of(settings) -> tuple[str, int, int, int]:
    return (settings.get("digest_frequency"), settings.get("digest_weekday"),
            settings.get("digest_monthday"), settings.get("digest_hour"))


def is_due(settings, at: int, tz) -> bool:
    freq, weekday, monthday, hour = schedule_of(settings)
    slot = latest_slot(freq, weekday, monthday, hour, at, tz)
    if slot is None:
        return False
    last = settings.get("digest_last_sent_at")
    if slot <= last:
        return False
    if freq == "biweekly" and slot < last + 13 * 86400:
        return False
    return True


def next_due(settings, tz, at: int | None = None) -> int | None:
    freq, weekday, monthday, hour = schedule_of(settings)
    return next_slot(freq, weekday, monthday, hour, at or now(), settings.get("digest_last_sent_at"), tz)


def describe(settings) -> str:
    freq, weekday, monthday, hour = schedule_of(settings)
    if freq == "off":
        return "Off"
    when = f"{hour:02d}:00"
    if freq == "daily":
        return f"Every day at {when}"
    if freq == "weekly":
        return f"Every {WEEKDAYS[weekday]} at {when}"
    if freq == "biweekly":
        return f"Every other {WEEKDAYS[weekday]} at {when}"
    return f"On day {monthday} of every month at {when}"


def gather(portal, start: int, end: int) -> dict:
    db, settings = portal.db, portal.settings
    human_agent = settings.get("human_agent")
    messages_in = db.scalar("SELECT COUNT(*) FROM messages WHERE direction = 'in' AND created_at BETWEEN ? AND ?",
                            (start, end))
    people = db.scalar("SELECT COUNT(DISTINCT conversation_id) FROM messages WHERE direction = 'in' "
                       "AND created_at BETWEEN ? AND ?", (start, end))
    new_people = db.scalar(
        "SELECT COUNT(*) FROM (SELECT conversation_id, MIN(created_at) AS first FROM messages "
        "GROUP BY conversation_id) WHERE first BETWEEN ? AND ?", (start, end))
    replies = db.scalar("SELECT COUNT(*) FROM messages WHERE direction = 'out' AND created_at BETWEEN ? AND ?",
                        (start, end))
    unanswered = []
    for conv in db.query("SELECT * FROM conversations WHERE last_inbound_at IS NOT NULL "
                         "ORDER BY last_inbound_at DESC"):
        if needs_reply(conv):
            window = reply_window(conv, human_agent, end)
            unanswered.append({"username": conv["peer_username"] or "someone", "since": conv["last_inbound_at"],
                               "open": window["open"], "closes_at": window["closes_at"],
                               "snippet": conv["last_snippet"] or "", "url": portal.link(f"/inbox/{conv['id']}")})
    published = [dict(p) | {"label": KIND_LABELS[p["kind"]]} for p in db.query(
        "SELECT * FROM posts WHERE status = 'published' AND published_at BETWEEN ? AND ? ORDER BY published_at",
        (start, end))]
    failed = [dict(p) | {"label": KIND_LABELS[p["kind"]], "url": portal.link(f"/posts/{p['id']}")}
              for p in db.query("SELECT * FROM posts WHERE status = 'failed' ORDER BY updated_at DESC")]
    upcoming = [dict(p) | {"label": KIND_LABELS[p["kind"]], "url": portal.link(f"/posts/{p['id']}")}
                for p in db.query("SELECT * FROM posts WHERE status = 'scheduled' AND scheduled_at <= ? "
                                  "ORDER BY scheduled_at", (end + 14 * 86400,))]
    latest = db.one("SELECT * FROM stats ORDER BY day DESC LIMIT 1")
    start_day = local(start, portal.tz).strftime("%Y-%m-%d")
    earlier = db.one("SELECT * FROM stats WHERE day <= ? ORDER BY day DESC LIMIT 1", (start_day,)) or \
        db.one("SELECT * FROM stats ORDER BY day LIMIT 1")
    followers = None
    if latest and latest["followers"] is not None:
        change = None
        if earlier and earlier["followers"] is not None and earlier["day"] != latest["day"]:
            change = latest["followers"] - earlier["followers"]
        followers = {"now": latest["followers"], "change": change, "posts": latest["media_count"]}
    problems = recent(db, limit=200, level="error", since=start)
    distinct: list[str] = []
    for row in problems:
        if row["message"] not in distinct:
            distinct.append(row["message"])
    return {
        "start": start, "end": end, "messages_in": messages_in, "people": people, "new_people": new_people,
        "replies": replies, "unanswered": unanswered, "published": published, "failed": failed,
        "upcoming": upcoming, "followers": followers, "error_count": len(problems), "errors": distinct[:5],
        "token_expires_at": settings.get("ig_token_expires_at") if settings.get("ig_token") else None,
        "token_status": settings.get("ig_token_status"),
        "dm_last_ok_at": settings.get("dm_last_ok_at"),
        "engagement": engagement.summary(portal, start, end),
        "schedule": describe(settings),
        "settings_url": portal.link("/settings#digest"),
    }


async def send(portal, manual: bool = False, at: int | None = None) -> dict:
    end = at or now()
    start = portal.settings.get("digest_last_sent_at") or end - 7 * 86400
    data = gather(portal, start, end)
    first = portal.format_time(start, "%d %b")
    last = portal.format_time(end, "%d %b")
    subject = f"Instagram summary {first} - {last}" if first != last else f"Instagram summary {last}"
    if data["unanswered"]:
        subject += f" ({len(data['unanswered'])} waiting for a reply)"
    await portal.send_email(subject, "digest", manual=manual, **data)
    if not manual:
        portal.settings.set("digest_last_sent_at", end)
    return data


async def run_if_due(portal) -> bool:
    if not is_due(portal.settings, now(), portal.tz) or not portal.email_configured() or portal.email_backoff():
        return False
    try:
        await send(portal)
    except MailError:
        return False
    return True
