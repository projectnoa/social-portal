"""Dashboard, activity log, media previews and the health check."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from .. import __version__, activity, digest, engagement
from ..dm import needs_reply, reply_window
from ..posts import thumb_path
from ..timeutil import now
from .deps import portal_of, render, require_user

router = APIRouter()


@router.get("/healthz")
async def healthz(request: Request):
    portal = portal_of(request)
    return JSONResponse({"ok": True, "version": __version__, "schema": portal.db.schema_version})


def _checklist(portal) -> list[dict]:
    s = portal.settings
    items = [
        {"done": bool(s.get("ig_token")) and s.get("ig_token_status") != "invalid",
         "label": "Connect Instagram (access token)", "href": "/settings#instagram"},
        {"done": portal.email_configured(), "label": "Set up email so you hear about new messages",
         "href": "/settings#email"},
        {"done": portal.storage_configured(), "label": "Add a storage bucket so posts can be published",
         "href": "/settings#storage"},
    ]
    return [i for i in items if not i["done"]]


@router.get("/")
async def dashboard(request: Request, user: str = Depends(require_user)):
    portal = portal_of(request)
    db, s = portal.db, portal.settings
    t = now()
    human_agent = s.get("human_agent")
    waiting = []
    for conv in db.query("SELECT * FROM conversations WHERE last_inbound_at IS NOT NULL "
                         "ORDER BY last_inbound_at DESC LIMIT 50"):
        if needs_reply(conv):
            waiting.append({"conv": conv, "window": reply_window(conv, human_agent, t)})
    upcoming = db.query("SELECT * FROM posts WHERE status IN ('scheduled', 'publishing') "
                        "ORDER BY scheduled_at LIMIT 5")
    counts = {row["status"]: row["n"] for row in db.query("SELECT status, COUNT(*) AS n FROM posts GROUP BY status")}
    published_week = db.scalar("SELECT COUNT(*) FROM posts WHERE status = 'published' AND published_at >= ?",
                               (t - 7 * 86400,))
    return render(
        request, "dashboard.html",
        checklist=_checklist(portal), waiting=waiting, upcoming=upcoming, counts=counts,
        published_week=published_week, events=activity.recent(db, limit=12),
        engagement_week=engagement.summary(portal, t - 7 * 86400, t),
        next_digest=digest.next_due(s, portal.tz), digest_schedule=digest.describe(s),
        token_days=int((s.get("ig_token_expires_at") - t) / 86400) if s.get("ig_token_expires_at") else None,
        now=t,
    )


@router.get("/activity")
async def activity_page(request: Request, level: str = "", kind: str = "", user: str = Depends(require_user)):
    portal = portal_of(request)
    level = level if level in activity.LEVELS else ""
    kinds = activity.kinds(portal.db)
    kind = kind if kind in kinds else ""
    rows = activity.recent(portal.db, limit=300, level=level or None, kind=kind or None)
    return render(request, "activity.html", rows=rows, level=level, kind=kind, kinds=kinds)


@router.get("/media/{media_id}/{variant}")
async def media_file(request: Request, media_id: int, variant: str, user: str = Depends(require_user)):
    portal = portal_of(request)
    row = portal.db.one("SELECT * FROM post_media WHERE id = ?", (media_id,))
    if row is None or variant not in ("thumb", "file"):
        raise HTTPException(404, "That file isn't here.")
    path = Path(row["path"])
    if variant == "thumb":
        thumb = thumb_path(path)
        if thumb.exists():
            return FileResponse(thumb, media_type="image/jpeg")
        if row["media_type"] != "image":
            raise HTTPException(404, "No preview for this video.")
    root = portal.config.uploads_dir.resolve()
    if not path.exists() or root not in path.resolve().parents:
        raise HTTPException(404, "The file was removed from the portal (published posts are cleaned up "
                                 "after the number of days set in Settings).")
    return FileResponse(path, media_type=row["content_type"])
