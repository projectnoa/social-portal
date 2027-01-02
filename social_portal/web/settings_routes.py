"""Settings page: Instagram connection, email, notifications, summary, storage, general, password."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request

from .. import digest, mailbox, threads, workers
from ..instagram import GraphError
from ..mailer import MailError, free_sender_warning
from ..security import MIN_PASSWORD_LENGTH, hash_password, new_csrf_token, verify_password
from ..storage import StorageError
from ..timeutil import valid_zone, zone_names
from .deps import check_csrf, flash, password_version, portal_of, redirect, render, require_user

router = APIRouter()

SECTIONS = ("instagram", "email", "replies", "notifications", "digest", "storage", "general", "password")


@router.get("/settings")
async def settings_page(request: Request, user: str = Depends(require_user)):
    portal = portal_of(request)
    imap = mailbox.ImapSettings.from_settings(portal.settings)
    return render(request, "settings.html", zones=zone_names(), weekdays=digest.WEEKDAYS,
                  imap_guess=mailbox.guess_imap_host(portal.settings.get("smtp_host")), imap=imap,
                  reply_to=threads.reply_address(portal.settings),
                  frequencies=digest.FREQUENCY_LABELS, next_digest=digest.next_due(portal.settings, portal.tz),
                  digest_schedule=digest.describe(portal.settings), min_length=MIN_PASSWORD_LENGTH)


def _secret(form, key: str, current: str) -> str:
    """Password fields are left empty in the page; empty means 'keep the saved value'."""
    value = str(form.get(key) or "")
    if form.get(f"clear_{key}") == "on":
        return ""
    return value if value else current


@router.post("/settings/{section}", dependencies=[Depends(check_csrf)])
async def save_section(request: Request, section: str, user: str = Depends(require_user)):
    if section not in SECTIONS:
        raise HTTPException(404, "Unknown settings section.")
    portal = portal_of(request)
    s = portal.settings
    form = await request.form()
    action = str(form.get("action") or "save")
    anchor = f"/settings#{section}"
    try:
        if section == "instagram":
            if action == "disconnect":
                s.update({"ig_token": "", "ig_token_status": "", "ig_token_error": ""})
                portal.record("instagram", "Instagram disconnected (token removed from the portal)", "warn")
                flash(request, "Token removed. Messages aren't checked and posts won't publish until you add one.")
            elif action == "refresh" and s.get("ig_api") == "facebook":
                flash(request, "This token comes from Unified login and is renewed in the Meta App Dashboard "
                               "(if it was set to expire at all) - there's nothing to renew here.")
            elif action == "refresh":
                if await workers.refresh_token_if_due(portal, force=True):
                    flash(request, f"Token renewed - valid until {portal.format_time(s.get('ig_token_expires_at'))}.")
                else:
                    flash(request, "Couldn't renew the token (Instagram only renews tokens that are at least "
                                   "a day old) - see Activity for details.", "error")
            elif action == "check":
                info = await portal.ig().me()
                s.update({"ig_token_status": "ok", "ig_token_error": "", "ig_username": info.get("username", ""),
                          "ig_account_type": info.get("account_type", "")})
                flash(request, f"Connected as @{info.get('username')}.")
            else:
                token = "".join(str(form.get("ig_token") or "").split())
                if not token:
                    raise ValueError("paste the access token first")
                info = await portal.connect_instagram(token, str(form.get("ig_account_id") or ""))
                flash(request, f"Connected as @{info.get('username')}. The first inbox check runs now "
                               "(it imports recent conversations without emailing you).")
        elif section == "replies":
            before = (s.get("imap_host"), s.get("imap_user"), s.get("imap_folder"), s.get("smtp_host"))
            s.update({
                "replies_enabled": form.get("replies_enabled") == "on",
                "imap_host": str(form.get("imap_host") or "").strip(),
                "imap_port": form.get("imap_port") or 993,
                "imap_security": form.get("imap_security") or "ssl",
                "imap_user": str(form.get("imap_user") or "").strip(),
                "imap_password": _secret(form, "imap_password", s.get("imap_password")),
                "imap_folder": str(form.get("imap_folder") or "INBOX").strip(),
                "reply_require_auth": form.get("reply_require_auth") == "on",
                "reply_confirm": form.get("reply_confirm") == "on",
            })
            if before != (s.get("imap_host"), s.get("imap_user"), s.get("imap_folder"), s.get("smtp_host")):
                s.update({"imap_uidvalidity": 0, "imap_last_uid": 0})  # new mailbox: start from its newest mail
            if action == "test":
                cfg = mailbox.ImapSettings.from_settings(s)
                count = await asyncio.to_thread(mailbox.check, cfg)
                flash(request, f"Mailbox works: logged in to {cfg.host} as {cfg.user}, "
                               f"{count} message(s) in {cfg.folder}.")
            else:
                flash(request, "Answering by email is on - replies to the portal's emails are sent to Instagram."
                      if s.get("replies_enabled") else "Answering by email is off.")
            if s.get("replies_enabled") and not s.get("reply_require_auth"):
                flash(request, "Sender verification is off: anyone who can fake your address and has seen one of "
                               "the portal's emails could send messages as you.", "warn")
            portal.kick("replies")
        elif section == "email":
            s.update({
                "smtp_host": form.get("smtp_host"), "smtp_port": form.get("smtp_port") or 587,
                "smtp_security": form.get("smtp_security") or "starttls", "smtp_user": form.get("smtp_user"),
                "smtp_password": _secret(form, "smtp_password", s.get("smtp_password")),
                "mail_from": form.get("mail_from"), "mail_to": form.get("mail_to"),
            })
            warning = free_sender_warning(s.get("mail_from"), s.get("smtp_host"))
            if warning:
                flash(request, warning, "warn")
            if action == "test":
                await portal.send_email("Social portal test email", "test")
                flash(request, f"Test email handed to {s.get('smtp_host')} for {', '.join(s.mail_recipients())}. "
                               "If it doesn't arrive within a few minutes, check spam, then your provider's "
                               "delivery log.")
            else:
                flash(request, "Email settings saved. Use 'Send a test email' to check them.")
        elif section == "notifications":
            s.update({
                "notify_new_dm": form.get("notify_new_dm") == "on",
                "notify_content": form.get("notify_content") or "preview",
                "notify_delay": form.get("notify_delay") or 0,
                "reminder_hours": form.get("reminder_hours") or 0,
                "notify_failures": form.get("notify_failures") == "on",
                "human_agent": form.get("human_agent") == "on",
                "poll_interval": form.get("poll_interval") or 120,
                "engagement_enabled": form.get("engagement_enabled") == "on",
            })
            portal.kick("dm")
            portal.kick("engagement")
            flash(request, "Notification settings saved.")
        elif section == "digest":
            if action == "send_now":
                await digest.send(portal, manual=True)
                flash(request, "Summary sent (the regular schedule is unchanged).")
            else:
                s.update({
                    "digest_frequency": form.get("digest_frequency") or "weekly",
                    "digest_weekday": form.get("digest_weekday") or 0,
                    "digest_monthday": form.get("digest_monthday") or 1,
                    "digest_hour": form.get("digest_hour") or 9,
                })
                nxt = digest.next_due(s, portal.tz)
                flash(request, "Summary schedule saved."
                      + (f" Next one: {portal.format_time(nxt)}." if nxt else " Summaries are off."))
        elif section == "storage":
            s.update({
                "s3_endpoint": str(form.get("s3_endpoint") or "").rstrip("/"),
                "s3_region": form.get("s3_region") or "", "s3_bucket": form.get("s3_bucket"),
                "s3_access_key": form.get("s3_access_key"),
                "s3_secret_key": _secret(form, "s3_secret_key", s.get("s3_secret_key")),
                "s3_prefix": form.get("s3_prefix") or "",
                "s3_public_base_url": str(form.get("s3_public_base_url") or "").rstrip("/"),
                "s3_url_expiry": form.get("s3_url_expiry") or 3600,
            })
            if action == "test":
                storage = await asyncio.to_thread(portal.storage)
                url = await asyncio.to_thread(storage.self_test, portal.config.uploads_dir / "staging")
                flash(request, f"Storage works: uploaded, opened the link ({url}) and deleted the test file.")
            else:
                flash(request, "Storage settings saved. Use 'Test storage' to check them.")
        elif section == "general":
            tz = str(form.get("timezone") or "UTC")
            if not valid_zone(tz):
                raise ValueError("unknown time zone")
            url = str(form.get("portal_url") or "").strip().rstrip("/")
            if url and not url.startswith(("http://", "https://")):
                raise ValueError("the portal address must start with http:// or https://")
            s.update({"timezone": tz, "portal_url": url, "keep_files_days": form.get("keep_files_days") or 14})
            flash(request, "Saved.")
        elif section == "password":
            current = str(form.get("current") or "")
            new = str(form.get("new") or "")
            if not verify_password(current, s.get("admin_password_hash")):
                raise ValueError("the current password is wrong")
            if len(new) < MIN_PASSWORD_LENGTH:
                raise ValueError(f"use at least {MIN_PASSWORD_LENGTH} characters")
            if new != str(form.get("confirm") or ""):
                raise ValueError("the new passwords don't match")
            s.set("admin_password_hash", hash_password(new))
            request.session.update({"pwv": password_version(portal), "csrf": new_csrf_token()})
            portal.record("auth", "Portal password changed (other sessions were signed out)")
            flash(request, "Password changed. Other browsers were signed out.")
    except GraphError as exc:
        flash(request, f"Instagram said: {exc}", "error")
    except (MailError, StorageError, ValueError, mailbox.MailboxError) as exc:
        flash(request, str(exc)[:1].upper() + str(exc)[1:], "error")
    except Exception as exc:  # noqa: BLE001 - show it rather than a blank error page
        if type(exc).__name__ == "NotConnected":
            flash(request, str(exc), "error")
        else:
            raise
    return redirect(anchor)
