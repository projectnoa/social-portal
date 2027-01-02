"""Creating, editing and scheduling posts."""

from __future__ import annotations

import asyncio
import re
import secrets
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from starlette.datastructures import UploadFile

from .. import media, posts
from ..timeutil import now, parse_local_input, to_local_input
from .deps import check_csrf, flash, portal_of, redirect, render, require_user

router = APIRouter()

MAX_UPLOAD_BYTES = 1024 * 1024 * 1024
EDITABLE_MAX_BYTES = 80 * 1024 * 1024
TABS = {
    "upcoming": ("Upcoming", ("scheduled", "publishing"), "scheduled_at ASC"),
    "drafts": ("Drafts", ("draft",), "updated_at DESC"),
    "published": ("Published", ("published",), "published_at DESC"),
    "failed": ("Failed", ("failed",), "updated_at DESC"),
}


def _first_media(db, post_ids: list[int]) -> dict[int, dict]:
    if not post_ids:
        return {}
    marks = ",".join("?" * len(post_ids))
    result: dict[int, dict] = {}
    for row in db.query(f"SELECT * FROM post_media WHERE post_id IN ({marks}) ORDER BY role DESC, position",
                        post_ids):
        result.setdefault(row["post_id"], dict(row))
    return result


@router.get("/posts")
async def list_posts(request: Request, tab: str = "upcoming", user: str = Depends(require_user)):
    portal = portal_of(request)
    tab = tab if tab in TABS else "upcoming"
    _, statuses, order = TABS[tab]
    marks = ",".join("?" * len(statuses))
    rows = portal.db.query(f"SELECT * FROM posts WHERE status IN ({marks}) ORDER BY {order} LIMIT 300", statuses)
    counts = {r["status"]: r["n"] for r in portal.db.query("SELECT status, COUNT(*) AS n FROM posts GROUP BY status")}
    tab_counts = {key: sum(counts.get(s, 0) for s in spec[1]) for key, spec in TABS.items()}
    return render(request, "posts.html", rows=rows, tab=tab, tabs=TABS, tab_counts=tab_counts,
                  thumbs=_first_media(portal.db, [r["id"] for r in rows]))


def _form_defaults(portal) -> dict:
    return {"kind": "image", "caption": "", "collaborators": "", "share_to_feed": True, "thumb_offset": "",
            "ai_label": False, "when": "schedule",
            "scheduled_local": to_local_input(now() + 3600 - now() % 900, portal.tz)}


@router.get("/posts/new")
async def new_post_form(request: Request, user: str = Depends(require_user)):
    portal = portal_of(request)
    return render(request, "post_new.html", form=_form_defaults(portal), errors=[],
                  storage_ready=portal.storage_configured(), connected=bool(portal.settings.get("ig_token")))


def _safe_name(name: str) -> str:
    base = Path(name or "upload").name
    return re.sub(r"[^A-Za-z0-9._-]+", "_", base)[-80:] or "upload"


def _save_upload(upload: UploadFile, folder: Path) -> Path:
    target = folder / f"{secrets.token_hex(6)}-{_safe_name(upload.filename or '')}"
    written = 0
    with target.open("wb") as out:
        while chunk := upload.file.read(1024 * 1024):
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                raise posts.PostError(f"{upload.filename} is larger than 1 GB")
            out.write(chunk)
    return target


@router.post("/posts/editable", dependencies=[Depends(check_csrf)])
async def editable_copy(request: Request, user: str = Depends(require_user)):
    """A JPEG copy of a photo the browser can't open itself (HEIC), so it can be cropped and edited."""
    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise HTTPException(400, "No file was sent.")
    data = await upload.read(EDITABLE_MAX_BYTES + 1)
    await upload.close()
    if len(data) > EDITABLE_MAX_BYTES:
        raise HTTPException(400, "That photo is too large to edit here.")
    try:
        jpeg = await asyncio.to_thread(media.editable_copy, data)
    except media.MediaError as exc:
        raise HTTPException(400, str(exc)) from exc
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/posts/new", dependencies=[Depends(check_csrf)])
async def create(request: Request, user: str = Depends(require_user)):
    portal = portal_of(request)
    form = await request.form()
    files = [f for f in form.getlist("files") if isinstance(f, UploadFile) and f.filename]
    alt_texts = [str(a) for a in form.getlist("alt_text")]
    cover = form.get("cover")
    cover = cover if isinstance(cover, UploadFile) and cover.filename else None
    values = {
        "kind": str(form.get("kind") or "image"),
        "caption": str(form.get("caption") or "").replace("\r\n", "\n"),
        "collaborators": str(form.get("collaborators") or ""),
        "share_to_feed": form.get("share_to_feed") == "on",
        "thumb_offset": str(form.get("thumb_offset") or "").strip(),
        "ai_label": form.get("ai_label") == "on",
        "when": str(form.get("when") or "schedule"),
        "scheduled_local": str(form.get("scheduled_local") or ""),
    }
    errors: list[str] = []
    scheduled_at = None
    status = {"now": "scheduled", "schedule": "scheduled", "draft": "draft"}.get(values["when"], "draft")
    if values["when"] == "now":
        scheduled_at = now()
    elif values["when"] == "schedule":
        try:
            scheduled_at = parse_local_input(values["scheduled_local"], portal.tz)
        except ValueError:
            errors.append("pick a date and time for the post")
    thumb_offset = None
    if values["thumb_offset"]:
        try:
            thumb_offset = int(float(values["thumb_offset"]) * 1000)
        except ValueError:
            errors.append("the cover frame time must be a number of seconds")
    if status == "scheduled" and not portal.storage_configured():
        errors.append("set up the storage bucket first (Settings > Storage) - Instagram downloads posts from it. "
                      "You can still save this as a draft.")

    incoming = portal.config.uploads_dir / "incoming" / secrets.token_hex(6)
    post_id = None
    warnings: list[str] = []
    if not errors:
        incoming.mkdir(parents=True, exist_ok=True)
        try:
            uploads = []
            for index, f in enumerate(files):
                path = await asyncio.to_thread(_save_upload, f, incoming)
                alt = alt_texts[index] if index < len(alt_texts) else ""
                uploads.append(posts.Upload(path, f.filename or path.name, alt))
            cover_upload = None
            if cover is not None and values["kind"] == "reel":
                cover_upload = posts.Upload(await asyncio.to_thread(_save_upload, cover, incoming),
                                            cover.filename or "cover")
            new = posts.NewPost(
                kind=values["kind"], files=uploads, caption=values["caption"],
                collaborators=values["collaborators"], cover=cover_upload,
                share_to_feed=values["share_to_feed"], thumb_offset_ms=thumb_offset,
                ai_label=values["ai_label"], status=status, scheduled_at=scheduled_at)
            post_id, warnings = await asyncio.to_thread(posts.create_post, portal, new)
        except (posts.PostError, media.MediaError) as exc:
            errors.append(str(exc))
        finally:
            shutil.rmtree(incoming, ignore_errors=True)
            for f in files + ([cover] if cover else []):
                await f.close()
    if errors:
        if files:
            errors.append("Your files need to be selected again.")
        return render(request, "post_new.html", status_code=400, form=values, errors=errors,
                      storage_ready=portal.storage_configured(), connected=bool(portal.settings.get("ig_token")))
    for w in warnings:
        flash(request, w, "warn")
    if values["when"] == "now":
        flash(request, "Publishing now - this page updates when it's done (videos can take a few minutes).")
    elif status == "scheduled":
        flash(request, f"Scheduled for {portal.format_time(scheduled_at)}.")
    else:
        flash(request, "Saved as a draft.")
    return redirect(f"/posts/{post_id}")


@router.get("/posts/{post_id}")
async def show_post(request: Request, post_id: int, user: str = Depends(require_user)):
    portal = portal_of(request)
    post = posts.get_post(portal.db, post_id)
    if post is None:
        raise HTTPException(404, "That post isn't in the portal.")
    return _render_post(request, portal, post)


def _render_post(request, portal, post, errors=None, status_code=200):
    rows = posts.post_media(portal.db, post["id"])
    return render(request, "post_detail.html", status_code=status_code, post=post,
                  options=posts.options_of(post),
                  items=[r for r in rows if r["role"] == "item"],
                  cover=next((r for r in rows if r["role"] == "cover"), None),
                  editable=post["status"] in ("draft", "scheduled", "failed"),
                  scheduled_local=to_local_input(post["scheduled_at"] or (now() + 3600 - now() % 900), portal.tz),
                  errors=errors or [], storage_ready=portal.storage_configured())


@router.post("/posts/{post_id}", dependencies=[Depends(check_csrf)])
async def change_post(request: Request, post_id: int, user: str = Depends(require_user)):
    portal = portal_of(request)
    post = posts.get_post(portal.db, post_id)
    if post is None:
        raise HTTPException(404, "That post isn't in the portal.")
    form = await request.form()
    action = str(form.get("action") or "save")
    try:
        if action == "delete":
            await asyncio.to_thread(posts.delete_post, portal, post_id)
            kept = " - it stays on Instagram (the API can't delete posts)." if post["status"] == "published" else "."
            flash(request, f"Post #{post_id} deleted from the portal{kept}")
            return redirect("/posts")
        if post["status"] not in ("draft", "scheduled", "failed"):
            raise posts.PostError(f"a {post['status']} post can't be changed")
        alt_texts = {int(k.split("_", 1)[1]): str(v) for k, v in form.items() if re.fullmatch(r"alt_\d+", k)}
        positions = {}
        for k, v in form.items():
            if re.fullmatch(r"pos_\d+", k):
                try:
                    positions[int(k.split("_", 1)[1])] = int(str(v))
                except ValueError:
                    pass
        if action in ("publish_now", "retry"):
            status, scheduled_at = "scheduled", now()
        elif action == "to_draft":
            status, scheduled_at = "draft", None
        else:
            status = "scheduled" if form.get("when") == "schedule" else "draft"
            scheduled_at = None
            if status == "scheduled":
                try:
                    scheduled_at = parse_local_input(str(form.get("scheduled_local") or ""), portal.tz)
                except ValueError as exc:
                    raise posts.PostError("pick a date and time for the post") from exc
        if status == "scheduled" and not portal.storage_configured():
            raise posts.PostError("set up the storage bucket first (Settings > Storage)")
        posts.update_post(
            portal, post_id, caption=str(form.get("caption", post["caption"])).replace("\r\n", "\n"),
            collaborators=str(form.get("collaborators") or ""), alt_texts=alt_texts, positions=positions,
            ai_label=form.get("ai_label") == "on", share_to_feed=form.get("share_to_feed") == "on",
            status=status, scheduled_at=scheduled_at)
    except posts.PostError as exc:
        return _render_post(request, portal, posts.get_post(portal.db, post_id), errors=[str(exc)], status_code=400)
    messages = {"publish_now": "Publishing now.", "retry": "Trying again now.", "to_draft": "Moved to drafts."}
    flash(request, messages.get(action) or (f"Saved - scheduled for {portal.format_time(scheduled_at)}."
                                            if status == "scheduled" else "Saved as a draft."))
    return redirect(f"/posts/{post_id}")
