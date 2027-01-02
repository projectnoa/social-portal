"""Likes and comments on your posts."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from .. import engagement
from ..core import NotConnected
from ..timeutil import now
from .deps import check_csrf, flash, portal_of, redirect, render, require_user

router = APIRouter()


def _portal_post_ids(db) -> dict[str, int]:
    rows = db.query("SELECT id, ig_media_id FROM posts WHERE ig_media_id IS NOT NULL")
    return {r["ig_media_id"]: r["id"] for r in rows}


@router.get("/engagement")
async def overview(request: Request, user: str = Depends(require_user)):
    portal = portal_of(request)
    db = portal.db
    t = now()
    posts = db.query("SELECT * FROM ig_media ORDER BY posted_at DESC LIMIT ?", (engagement.TRACK_POSTS,))
    comments = db.query("SELECT c.*, m.caption FROM comments c JOIN ig_media m ON m.id = c.media_id "
                        "WHERE c.mine = 0 ORDER BY c.created_at DESC LIMIT 40")
    # comments you've answered: a later reply of yours in the same thread
    answered = {r["id"] for r in db.query(
        "SELECT c.id FROM comments c WHERE c.mine = 0 AND EXISTS (SELECT 1 FROM comments m WHERE m.mine = 1 "
        "AND m.parent_id = COALESCE(c.parent_id, c.id) AND m.created_at >= c.created_at)")}
    return render(request, "engagement.html", posts=posts, comments=comments, answered=answered,
                  week=engagement.summary(portal, t - 7 * 86400, t), short=engagement.short,
                  portal_posts=_portal_post_ids(db), now=t)


@router.post("/engagement/check", dependencies=[Depends(check_csrf)])
async def check_now(request: Request, user: str = Depends(require_user)):
    portal = portal_of(request)
    if not portal.settings.get("ig_token"):
        flash(request, "Connect Instagram first (Settings > Instagram).", "error")
        return redirect("/settings#instagram")
    if portal.settings.get("engagement_comments") == "no_permission":
        portal.settings.set("engagement_comments_checked_at", 0)  # try reading comments again
    portal.kick("engagement")
    flash(request, "Checking likes and comments - reload in a few seconds.")
    return redirect("/engagement")


def _render_post(request: Request, media_id: str, error: str = "", draft: str = "", draft_for: str = "",
                 status_code: int = 200):
    portal = portal_of(request)
    db = portal.db
    post = db.one("SELECT * FROM ig_media WHERE id = ?", (media_id,))
    if post is None:
        raise HTTPException(404, "The portal doesn't follow that post.")
    rows = db.query("SELECT * FROM comments WHERE media_id = ? ORDER BY created_at", (media_id,))
    top = [r for r in rows if not r["parent_id"]]
    replies: dict[str, list] = {}
    for r in rows:
        if r["parent_id"]:
            replies.setdefault(r["parent_id"], []).append(r)
    history = db.query("SELECT * FROM media_daily WHERE media_id = ? ORDER BY day DESC LIMIT 30", (media_id,))
    return render(request, "engagement_post.html", status_code=status_code, post=post, top=list(reversed(top)),
                  replies=replies, history=history, portal_post=_portal_post_ids(db).get(media_id),
                  error=error, draft=draft, draft_for=draft_for, comment_max=engagement.COMMENT_MAX)


@router.get("/engagement/{media_id}")
async def post_page(request: Request, media_id: str, user: str = Depends(require_user)):
    return _render_post(request, media_id)


async def _answer(request: Request, media_id: str, action, done: str, target: str):
    """Run a reply/comment/hide; on success go back where the form was, on failure show the post page."""
    form = await request.form()
    text = str(form.get("text") or "")
    try:
        await action(portal_of(request), form)
    except (engagement.CommentError, NotConnected) as exc:
        return _render_post(request, media_id, error=str(exc), draft=text, draft_for=target, status_code=400)
    flash(request, done)
    if form.get("back") == "overview":
        return redirect("/engagement")
    return redirect(f"/engagement/{media_id}" + (f"#c{target}" if target and target != "new" else "#comments"))


@router.post("/engagement/{media_id}/reply", dependencies=[Depends(check_csrf)])
async def reply(request: Request, media_id: str, user: str = Depends(require_user)):
    form = await request.form()
    comment_id = str(form.get("comment_id") or "")
    row = portal_of(request).db.one("SELECT parent_id FROM comments WHERE id = ? AND media_id = ?",
                                    (comment_id, media_id))
    if row is None:
        raise HTTPException(404, "That comment isn't in the portal.")
    return await _answer(request, media_id, lambda p, f: engagement.reply(p, comment_id, str(f.get("text") or "")),
                         "Reply sent.", row["parent_id"] or comment_id)


@router.post("/engagement/{media_id}/comment", dependencies=[Depends(check_csrf)])
async def comment(request: Request, media_id: str, user: str = Depends(require_user)):
    return await _answer(request, media_id, lambda p, f: engagement.add_comment(p, media_id, str(f.get("text") or "")),
                         "Comment posted.", "new")


@router.post("/engagement/{media_id}/hide", dependencies=[Depends(check_csrf)])
async def hide(request: Request, media_id: str, user: str = Depends(require_user)):
    form = await request.form()
    comment_id = str(form.get("comment_id") or "")
    hidden = form.get("hide") == "1"
    if portal_of(request).db.one("SELECT 1 FROM comments WHERE id = ? AND media_id = ?",
                                 (comment_id, media_id)) is None:
        raise HTTPException(404, "That comment isn't in the portal.")
    return await _answer(request, media_id, lambda p, f: engagement.set_hidden(p, comment_id, hidden),
                         "Comment hidden - only its writer still sees it." if hidden else "Comment shown again.",
                         comment_id)


@router.get("/engagement/{media_id}/thumb")
async def post_thumb(request: Request, media_id: str, user: str = Depends(require_user)):
    path = engagement.thumb_file(portal_of(request), media_id)
    if path is None:
        raise HTTPException(404, "No picture of this post yet.")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
