"""Helpers shared by the routes: login checks, CSRF, flash messages, rendering."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from .. import __version__
from ..core import Portal
from ..security import new_csrf_token


class LoginRequired(Exception):
    def __init__(self, next_url: str = "/"):
        super().__init__(next_url)
        self.next_url = next_url


class SetupRequired(Exception):
    pass


def portal_of(request: Request) -> Portal:
    return request.app.state.portal


def password_version(portal: Portal) -> str:
    stored = portal.settings.get("admin_password_hash")
    return stored[-12:] if stored else ""


def is_logged_in(request: Request) -> bool:
    version = password_version(portal_of(request))
    return bool(version) and request.session.get("user") == "admin" and request.session.get("pwv") == version


def require_user(request: Request) -> str:
    if not password_version(portal_of(request)):
        raise SetupRequired()
    if not is_logged_in(request):
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise LoginRequired(target)
    return "admin"


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = new_csrf_token()
        request.session["csrf"] = token
    return token


async def check_csrf(request: Request) -> None:
    form = await request.form()
    sent = form.get("csrf") or request.headers.get("x-csrf-token") or ""
    expected = request.session.get("csrf") or ""
    if not expected or not isinstance(sent, str) or not hmac.compare_digest(sent, expected):
        raise HTTPException(status_code=400, detail="This form expired. Go back, reload the page and try again.")


def flash(request: Request, message: str, level: str = "ok") -> None:
    messages = list(request.session.get("flash") or [])
    messages.append([level, message])
    request.session["flash"] = messages


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def safe_next(url: str | None) -> str:
    if not url or not url.startswith("/") or url.startswith("//") or "\\" in url:
        return "/"
    return url


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def render(request: Request, name: str, status_code: int = 200, **context: Any):
    return request.app.state.templates.TemplateResponse(request, name, context, status_code=status_code)


def context_processor(request: Request) -> dict[str, Any]:
    portal = portal_of(request)
    logged_in = is_logged_in(request)
    flashes = request.session.pop("flash", []) if logged_in or request.session.get("flash") else []
    unread = portal.db.scalar("SELECT COALESCE(SUM(unread), 0) FROM conversations") if logged_in else 0
    return {
        "portal": portal,
        "settings": portal.settings,
        "csrf_token": csrf_token(request),
        "flashes": flashes,
        "logged_in": logged_in,
        "unread_total": unread,
        "version": __version__,
        "path": request.url.path,
    }
