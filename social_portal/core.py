"""The Portal object: database, settings, Instagram client, storage and email in one place.
Shared by the web app and the background jobs."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import __version__, activity, mailer
from .config import Config
from .db import Database
from .instagram import GraphError, InstagramClient, api_mode_for
from .security import SecretBox, load_or_create_key, new_setup_code
from .settings import Settings
from .storage import S3Settings, S3Storage, detect_aws_region, needs_region_lookup
from .timeutil import ago, fmt, now, until, zone

log = logging.getLogger("social_portal")

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"


class NotConnected(Exception):
    """No Instagram token has been saved yet (or it was marked invalid)."""


class Portal:
    def __init__(self, config: Config):
        self.config = config
        config.data_dir.mkdir(parents=True, exist_ok=True)
        config.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(config.db_path)
        self.box = SecretBox.from_keyfile(config.keys_dir / "secrets.key")
        self.session_key = load_or_create_key(config.keys_dir / "session.key",
                                              lambda: secrets.token_urlsafe(48).encode()).decode()
        self.settings = Settings(self.db, self.box)
        self.mail_env = mailer.template_env(TEMPLATES_DIR)
        self.mail_env.filters.update(dt=self.format_time, ago=ago, until=until)
        self.events: dict[str, asyncio.Event] = {}
        self._ig: InstagramClient | None = None
        self._ig_key: tuple | None = None
        # replaceable in tests
        self.ig_transport = None
        self.ig_min_interval = 0.55
        self.worker_start_delay = 1.0   # multiplier for the jobs' start-up delays
        self.s3_client = None
        self.http_transport = None      # downloads from Instagram's CDN
        self.smtp_send: Callable[..., None] = mailer.send
        if not self.settings.get("digest_last_sent_at"):
            # the first summary covers the time since installation
            self.settings.set("digest_last_sent_at", now())

    # --- helpers ---------------------------------------------------------------------
    @property
    def tz(self):
        return zone(self.settings.get("timezone"))

    def format_time(self, ts, pattern: str = "%a %d %b, %H:%M") -> str:
        return fmt(ts, self.tz, pattern)

    def link(self, path: str) -> str | None:
        base = self.settings.get("portal_url").rstrip("/")
        return f"{base}{path}" if base else None

    def event(self, name: str) -> asyncio.Event:
        if name not in self.events:
            self.events[name] = asyncio.Event()
        return self.events[name]

    def kick(self, name: str) -> None:
        """Wake a background job now instead of at its next interval."""
        self.event(name).set()

    def record(self, kind: str, message: str, level: str = "info", link: str | None = None) -> None:
        activity.record(self.db, kind, message, level, link)

    # --- setup code (first login) -------------------------------------------------------
    def setup_code(self, create: bool = True) -> str | None:
        if self.settings.get("admin_password_hash"):
            return None
        path = self.config.setup_code_path
        if path.exists():
            return path.read_text().strip() or None
        if not create:
            return None
        code = new_setup_code()
        path.write_text(code + "\n")
        path.chmod(0o600)
        return code

    def clear_setup_code(self) -> None:
        self.config.setup_code_path.unlink(missing_ok=True)

    # --- Instagram ------------------------------------------------------------------------
    def ig(self) -> InstagramClient:
        token = self.settings.get("ig_token")
        if not token:
            raise NotConnected("Instagram isn't connected yet - add the access token in Settings")
        key = (token, self.settings.get("graph_version"), self.settings.get("ig_user_id"),
               self.settings.get("ig_api"))
        if key != self._ig_key:
            old = self._ig
            self._ig = InstagramClient(token, key[1], ig_id=key[2] or "me", mode=key[3],
                                       transport=self.ig_transport, min_interval=self.ig_min_interval)
            self._ig_key = key
            if old is not None:
                try:
                    asyncio.get_running_loop().create_task(old.aclose())
                except RuntimeError:
                    pass
        return self._ig

    async def close(self) -> None:
        if self._ig is not None:
            await self._ig.aclose()
            self._ig = None
            self._ig_key = None

    async def connect_instagram(self, token: str, account_id: str = "") -> dict:
        """Check a newly pasted token and store it with the account details.

        Instagram Login tokens identify the account themselves. A Unified Login token can cover
        several accounts; the one to use is found through the token, or given as account_id."""
        mode = api_mode_for(token)
        account_id = "".join(ch for ch in account_id if ch.isdigit())
        probe = InstagramClient(token, self.settings.get("graph_version"), ig_id=account_id or "me", mode=mode,
                                transport=self.ig_transport, min_interval=0)
        try:
            if mode == "facebook" and not account_id:
                accounts = await probe.assigned_accounts()
                if len(accounts) > 1:
                    names = ", ".join(f"@{a.get('username') or '?'} ({a['id']})" for a in accounts)
                    raise ValueError(f"this token covers several Instagram accounts: {names} - "
                                     "enter the ID of the one to use in 'Instagram account ID'")
            info = await probe.me()
        finally:
            await probe.aclose()
        user_id = str(info.get("user_id") or info.get("id") or "")
        account_type = str(info.get("account_type") or "")
        previous_user = self.settings.get("ig_user_id")
        t = now()
        self.settings.update({
            "ig_token": token, "ig_api": mode, "ig_user_id": user_id, "ig_username": info.get("username", ""),
            "ig_name": info.get("name", ""), "ig_account_type": account_type,
            "ig_token_saved_at": t, "ig_token_refreshed_at": 0,
            # Instagram Login tokens from the App Dashboard last 60 days (exact after the first renewal);
            # Unified Login system-user tokens normally never expire (0 = no known expiry)
            "ig_token_expires_at": t + 60 * 86400 if mode == "instagram" else 0,
            "ig_token_status": "ok", "ig_token_error": "",
            "engagement_comments": "",  # a new token may carry the comments permission
        })
        if previous_user and previous_user != user_id:
            self.settings.set("dm_initial_sync_done", False)
        kind = "Unified login token" if mode == "facebook" else "Instagram login token"
        self.record("instagram", f"Connected to @{info.get('username')} ({kind})")
        self.kick("dm")
        self.kick("engagement")
        return info

    async def mark_token_invalid(self, err: GraphError) -> None:
        if self.settings.get("ig_token_status") == "invalid":
            return
        self.settings.update({"ig_token_status": "invalid", "ig_token_error": str(err)})
        self.record("instagram", f"Instagram rejected the access token: {err}", "error", "/settings#instagram")
        await self.alert(
            "token_invalid", "Instagram access token stopped working",
            "Instagram rejected the portal's access token, so new messages aren't being checked and "
            "scheduled posts won't publish.\n\n"
            f"Instagram said: {err}\n\n"
            "To fix it: generate a new token for your account in the Meta App Dashboard "
            "(Use cases > Instagram > Customize > API setup with Unified login - or 'with Instagram login' "
            "on older apps - > Generate token) and paste it in Settings > Instagram. "
            "That needs your Instagram or Facebook login.",
            link="/settings#instagram", cooldown_hours=24)

    # --- storage --------------------------------------------------------------------------
    def storage(self) -> S3Storage:
        cfg = S3Settings.from_settings(self.settings)
        if cfg.configured and needs_region_lookup(cfg.endpoint, cfg.region) and self.s3_client is None:
            cfg.region = detect_aws_region(cfg.bucket)
            self.settings.set("s3_region", cfg.region)  # remember it
            self.record("storage", f"Bucket '{cfg.bucket}' is in AWS region {cfg.region}")
        return S3Storage(cfg, client=self.s3_client)

    def storage_configured(self) -> bool:
        return S3Settings.from_settings(self.settings).configured

    # --- email ----------------------------------------------------------------------------
    def email_configured(self) -> bool:
        return mailer.SmtpSettings.from_settings(self.settings).configured

    def render_email(self, template: str, **context: Any) -> tuple[str, str]:
        base = {"portal_url": self.settings.get("portal_url").rstrip("/"),
                "username": self.settings.get("ig_username"), "now": now()}
        base.update(context)
        text = self.mail_env.get_template(f"{template}.txt").render(**base)
        html = self.mail_env.get_template(f"{template}.html").render(**base)
        return text, html

    async def send_email(self, subject: str, template: str, headers: dict[str, str] | None = None,
                         images: list[tuple[str, Path]] | None = None, **context: Any) -> None:
        """images: (content id, JPEG file) pairs shown in the HTML as <img src="cid:...">."""
        cfg = mailer.SmtpSettings.from_settings(self.settings)
        text, html = self.render_email(template, **context)
        inline = []
        for cid, path in images or []:
            try:
                inline.append((cid, path.read_bytes()))
            except OSError:
                pass
        # marks the mail as automatic: out-of-office replies stay quiet, and the reply reader
        # never mistakes the portal's own mail for an answer
        all_headers = {"Auto-Submitted": "auto-generated", "X-Social-Portal": __version__, **(headers or {})}
        try:
            await asyncio.to_thread(self.smtp_send, cfg, subject, text, html, headers=all_headers,
                                    images=inline)
        except mailer.MailError as exc:
            self.settings.update({"email_last_error": str(exc), "email_last_error_at": now()})
            self.record("email", f"Couldn't send \"{subject}\": {exc}", "error", "/settings#email")
            raise
        self.settings.update({"email_last_error": "", "email_last_ok_at": now()})
        self.record("email", f"Sent \"{subject}\"")

    def email_backoff(self) -> bool:
        """True while we should wait before retrying after a failed send (10 minutes)."""
        last = self.settings.get("email_last_error_at")
        return bool(self.settings.get("email_last_error")) and now() - last < 600

    async def alert(self, kind: str, title: str, body: str, link: str | None = None,
                    cooldown_hours: float = 12) -> bool:
        """Email about something that needs attention, at most once per cooldown per kind."""
        if not self.settings.get("notify_failures") or not self.email_configured():
            return False
        sent: dict = self.settings.get("alerts_sent")
        t = now()
        if t - int(sent.get(kind, 0)) < cooldown_hours * 3600:
            return False
        try:
            await self.send_email(f"Social portal: {title}", "alert", title=title, body=body,
                                  url=self.link(link) if link else self.link("/"))
        except mailer.MailError:
            return False
        sent[kind] = t
        self.settings.set("alerts_sent", sent)
        return True

    def clear_alert(self, kind: str) -> None:
        sent: dict = self.settings.get("alerts_sent")
        if kind in sent:
            sent.pop(kind)
            self.settings.set("alerts_sent", sent)
