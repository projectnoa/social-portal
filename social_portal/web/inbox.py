"""Direct message inbox."""

from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request

from .. import dm
from ..core import NotConnected
from ..timeutil import now
from .deps import check_csrf, flash, portal_of, redirect, render, require_user

router = APIRouter()


@router.get("/inbox")
async def inbox(request: Request, user: str = Depends(require_user)):
    portal = portal_of(request)
    human_agent = portal.settings.get("human_agent")
    t = now()
    rows = []
    for conv in portal.db.query("SELECT * FROM conversations WHERE last_message_at IS NOT NULL "
                                "ORDER BY last_message_at DESC LIMIT 500"):
        rows.append({"conv": conv, "needs_reply": dm.needs_reply(conv), "seen": dm.is_dismissed(conv),
                     "window": dm.reply_window(conv, human_agent, t)})
    return render(request, "inbox.html", rows=rows, now=t)


@router.post("/inbox/check", dependencies=[Depends(check_csrf)])
async def check_now(request: Request, user: str = Depends(require_user)):
    portal = portal_of(request)
    if not portal.settings.get("ig_token"):
        flash(request, "Connect Instagram first (Settings > Instagram).", "error")
        return redirect("/settings#instagram")
    portal.kick("dm")
    flash(request, "Checking for new messages - reload in a few seconds.")
    back = request.headers.get("referer") or "/inbox"
    return redirect(back if back.startswith(str(request.base_url)) else "/inbox")


@router.get("/inbox/{conversation_id}")
async def conversation(request: Request, conversation_id: str, user: str = Depends(require_user)):
    portal = portal_of(request)
    conv = portal.db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
    if conv is None:
        raise HTTPException(404, "That conversation isn't in the portal.")
    messages = []
    for m in portal.db.query("SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
                             (conversation_id,)):
        messages.append({"m": m, "attachments": json.loads(m["attachments"] or "[]")})
    dm.mark_read(portal.db, conversation_id)
    window = dm.reply_window(conv, portal.settings.get("human_agent"))
    return render(request, "conversation.html", conv=conv, messages=messages, window=window,
                  labels=dm.ATTACHMENT_LABELS, max_bytes=dm.REPLY_MAX_BYTES, draft="",
                  needs_reply=dm.needs_reply(conv), seen=dm.is_dismissed(conv))


@router.post("/inbox/{conversation_id}/reply", dependencies=[Depends(check_csrf)])
async def reply(request: Request, conversation_id: str, text: Annotated[str, Form()] = "",
                user: str = Depends(require_user)):
    portal = portal_of(request)
    try:
        parts = await dm.send_reply(portal, conversation_id, text)
    except (dm.ReplyError, NotConnected) as exc:
        conv = portal.db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
        if conv is None:
            raise HTTPException(404, "That conversation isn't in the portal.") from exc
        messages = [{"m": m, "attachments": json.loads(m["attachments"] or "[]")} for m in portal.db.query(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid", (conversation_id,))]
        return render(request, "conversation.html", status_code=400, conv=conv, messages=messages,
                      window=dm.reply_window(conv, portal.settings.get("human_agent")),
                      labels=dm.ATTACHMENT_LABELS, max_bytes=dm.REPLY_MAX_BYTES, draft=text, error=str(exc),
                      needs_reply=dm.needs_reply(conv), seen=dm.is_dismissed(conv))
    flash(request, "Sent." if parts == 1 else f"Sent in {parts} messages (Instagram allows 1000 bytes each).")
    return redirect(f"/inbox/{conversation_id}")


def _back(request: Request, fallback: str) -> str:
    referer = request.headers.get("referer") or ""
    base = str(request.base_url)
    return "/" + referer[len(base):] if referer.startswith(base) else fallback


@router.post("/inbox/{conversation_id}/seen", dependencies=[Depends(check_csrf)])
async def mark_seen(request: Request, conversation_id: str, user: str = Depends(require_user)):
    portal = portal_of(request)
    conv = portal.db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
    if conv is None:
        raise HTTPException(404, "That conversation isn't in the portal.")
    dm.dismiss(portal, conversation_id)
    flash(request, f"@{conv['peer_username'] or 'someone'} marked as seen - it comes back if they write again.")
    return redirect(_back(request, f"/inbox/{conversation_id}"))


@router.post("/inbox/{conversation_id}/unseen", dependencies=[Depends(check_csrf)])
async def mark_unseen(request: Request, conversation_id: str, user: str = Depends(require_user)):
    portal = portal_of(request)
    if portal.db.one("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)) is None:
        raise HTTPException(404, "That conversation isn't in the portal.")
    dm.undismiss(portal, conversation_id)
    flash(request, "Back in the waiting list.")
    return redirect(_back(request, f"/inbox/{conversation_id}"))
