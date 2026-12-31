"""First-run setup, login and logout."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request

from ..security import MIN_PASSWORD_LENGTH, codes_match, hash_password, new_csrf_token, verify_password
from ..timeutil import valid_zone
from .deps import (check_csrf, client_ip, flash, is_logged_in, password_version, portal_of, redirect, render,
                   safe_next)

router = APIRouter()


@router.get("/setup")
async def setup_form(request: Request):
    portal = portal_of(request)
    if password_version(portal):
        return redirect("/login")
    portal.setup_code()  # make sure one exists (the installer prints it)
    return render(request, "setup.html", error=None, min_length=MIN_PASSWORD_LENGTH)


@router.post("/setup", dependencies=[Depends(check_csrf)])
async def setup_submit(request: Request, code: Annotated[str, Form()], password: Annotated[str, Form()],
                       confirm: Annotated[str, Form()], timezone: Annotated[str, Form()] = ""):
    portal = portal_of(request)
    if password_version(portal):
        return redirect("/login")
    throttle = request.app.state.throttle
    key = f"setup:{client_ip(request)}"
    error = None
    expected = portal.setup_code()
    if throttle.wait_seconds(key):
        error = f"Too many attempts - wait {throttle.wait_seconds(key)} seconds."
    elif not expected or not codes_match(code, expected):
        throttle.failed(key)
        error = "That setup code is wrong. It was printed when the portal was installed."
    elif len(password) < MIN_PASSWORD_LENGTH:
        error = f"Use at least {MIN_PASSWORD_LENGTH} characters."
    elif password != confirm:
        error = "The two passwords don't match."
    if error:
        return render(request, "setup.html", status_code=400, error=error, min_length=MIN_PASSWORD_LENGTH)

    throttle.succeeded(key)
    settings = portal.settings
    settings.set("admin_password_hash", hash_password(password))
    portal.clear_setup_code()
    if not settings.get("portal_url"):
        settings.set("portal_url", str(request.base_url).rstrip("/"))
    if timezone and valid_zone(timezone) and settings.get("timezone") == "UTC":
        settings.set("timezone", timezone)
    request.session.clear()
    request.session.update({"user": "admin", "pwv": password_version(portal), "csrf": new_csrf_token()})
    portal.record("auth", f"Portal password set from {client_ip(request)}")
    flash(request, "Password set. Next: connect Instagram, email and storage below.")
    return redirect("/settings")


@router.get("/login")
async def login_form(request: Request, next: str = "/"):
    portal = portal_of(request)
    if not password_version(portal):
        return redirect("/setup")
    if is_logged_in(request):
        return redirect(safe_next(next))
    return render(request, "login.html", error=None, next=safe_next(next))


@router.post("/login", dependencies=[Depends(check_csrf)])
async def login_submit(request: Request, password: Annotated[str, Form()], next: Annotated[str, Form()] = "/"):
    portal = portal_of(request)
    throttle = request.app.state.throttle
    ip = client_ip(request)
    wait = throttle.wait_seconds(ip)
    if wait:
        return render(request, "login.html", status_code=429, next=safe_next(next),
                      error=f"Too many wrong passwords - wait {wait} seconds.")
    stored = portal.settings.get("admin_password_hash")
    if not stored:
        return redirect("/setup")
    if not verify_password(password, stored):
        throttle.failed(ip)
        portal.record("auth", f"Wrong portal password from {ip}", "warn")
        return render(request, "login.html", status_code=401, next=safe_next(next), error="Wrong password.")
    throttle.succeeded(ip)
    request.session.clear()
    request.session.update({"user": "admin", "pwv": password_version(portal), "csrf": new_csrf_token()})
    return redirect(safe_next(next))


@router.post("/logout", dependencies=[Depends(check_csrf)])
async def logout(request: Request):
    request.session.clear()
    return redirect("/login")
