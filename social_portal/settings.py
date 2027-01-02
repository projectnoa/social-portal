"""Settings changed in the portal, stored in the database. Secrets are encrypted."""

from __future__ import annotations

import json
from typing import Any

from .db import Database
from .security import SecretBox

DEFAULTS: dict[str, Any] = {
    # general
    "timezone": "UTC",
    "portal_url": "",              # used for links in emails, e.g. https://10.0.0.50
    "graph_version": "v26.0",
    "keep_files_days": 14,         # delete a post's local files this long after it's published
    # direct messages
    "poll_interval": 120,          # seconds between inbox checks
    "human_agent": False,          # use the HUMAN_AGENT tag (7-day window) - needs Meta's approval
    # notifications
    "notify_new_dm": True,
    "notify_content": "preview",   # full | preview | none
    "notify_delay": 60,            # wait this long so a burst of messages becomes one email
    "reminder_hours": 4,           # remind this long before the reply window closes (0 = off)
    "notify_failures": True,       # email when posting fails, the token breaks, checks keep failing
    "engagement_enabled": True,    # follow likes and comments on the newest posts
    # summary email
    "digest_frequency": "weekly",  # off | daily | weekly | biweekly | monthly
    "digest_weekday": 0,           # 0 = Monday
    "digest_monthday": 1,
    "digest_hour": 9,
    # email (SMTP)
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_security": "starttls",   # starttls | ssl | none
    "smtp_user": "",
    "smtp_password": "",
    "mail_from": "",
    "mail_to": "",
    # answering by email: the portal reads replies from a mailbox over IMAP
    "replies_enabled": False,
    "imap_host": "",               # empty = guessed from the SMTP server (smtp.gmail.com -> imap.gmail.com)
    "imap_port": 993,
    "imap_security": "ssl",        # ssl | starttls
    "imap_user": "",               # empty = the SMTP username
    "imap_password": "",           # empty = the SMTP password
    "imap_folder": "INBOX",
    "reply_require_auth": True,    # only act on replies the receiving server verified (DMARC/DKIM)
    "reply_confirm": True,         # email a confirmation after a reply was sent (failures are always emailed)
    # S3-compatible storage for the temporary public links Meta downloads media from
    "s3_endpoint": "",
    "s3_region": "",               # empty: "auto" for R2, looked up automatically for AWS
    "s3_bucket": "",
    "s3_access_key": "",
    "s3_secret_key": "",
    "s3_prefix": "social-portal-tmp/",
    "s3_public_base_url": "",      # empty = presigned links
    "s3_url_expiry": 3600,
    # Instagram connection
    "ig_token": "",
    "ig_api": "instagram",         # instagram = Instagram Login token; facebook = Unified Login token
    "ig_user_id": "",
    "ig_username": "",
    "ig_name": "",
    "ig_account_type": "",
    "ig_token_saved_at": 0,
    "ig_token_refreshed_at": 0,
    "ig_token_expires_at": 0,
    "ig_token_status": "",         # ok | invalid | ""
    "ig_token_error": "",
    # login
    "admin_password_hash": "",
    # state kept by the background jobs
    "dm_initial_sync_done": False,
    "dm_last_poll_at": 0,
    "dm_last_ok_at": 0,
    "dm_last_error": "",
    "dm_failing_since": 0,
    "digest_last_sent_at": 0,
    "email_last_error": "",
    "email_last_error_at": 0,
    "email_last_ok_at": 0,
    "imap_uidvalidity": 0,
    "imap_last_uid": 0,
    "imap_last_ok_at": 0,
    "imap_last_error": "",
    "imap_failing_since": 0,
    "engagement_started_at": 0,
    "engagement_last_ok_at": 0,
    "engagement_last_error": "",
    "engagement_comments": "",     # "" not known yet | ok | no_permission
    "engagement_comments_checked_at": 0,
    "engagement_likes_logged_at": 0,
    "alerts_sent": {},
}

SECRET_KEYS = frozenset({"ig_token", "smtp_password", "s3_secret_key", "imap_password"})

CHOICES: dict[str, tuple[str, ...]] = {
    "notify_content": ("full", "preview", "none"),
    "digest_frequency": ("off", "daily", "weekly", "biweekly", "monthly"),
    "smtp_security": ("starttls", "ssl", "none"),
    "ig_api": ("instagram", "facebook"),
    "imap_security": ("ssl", "starttls"),
    "engagement_comments": ("", "ok", "no_permission"),
}

LIMITS: dict[str, tuple[int, int]] = {
    "poll_interval": (60, 3600),
    "notify_delay": (0, 3600),
    "reminder_hours": (0, 23),
    "digest_weekday": (0, 6),
    "digest_monthday": (1, 28),
    "digest_hour": (0, 23),
    "keep_files_days": (0, 3650),
    "smtp_port": (1, 65535),
    "imap_port": (1, 65535),
    "s3_url_expiry": (300, 7 * 24 * 3600),
}

LABELS: dict[str, str] = {
    "poll_interval": "The check interval (seconds)",
    "notify_delay": "The gathering delay (seconds)",
    "reminder_hours": "The reminder time (hours)",
    "digest_weekday": "The day of the week",
    "digest_monthday": "The day of the month",
    "digest_hour": "The hour",
    "keep_files_days": "Days to keep files",
    "smtp_port": "The SMTP port",
    "imap_port": "The IMAP port",
    "imap_security": "IMAP security",
    "s3_url_expiry": "The link lifetime (seconds)",
    "notify_content": "What the email shows",
    "digest_frequency": "How often",
    "smtp_security": "Security",
}


def coerce(key: str, value: Any) -> Any:
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "on", "yes"}
        return bool(value)
    if isinstance(default, int):
        label = LABELS.get(key, key)
        try:
            number = int(str(value).strip() or 0) if not isinstance(value, int) else value
        except ValueError:
            raise ValueError(f"{label} must be a whole number") from None
        if key in LIMITS:
            low, high = LIMITS[key]
            if not low <= number <= high:
                raise ValueError(f"{label} must be between {low} and {high}")
        return number
    if isinstance(default, dict):
        if not isinstance(value, dict):
            raise ValueError(f"{key} must be a mapping")
        return value
    text = "" if value is None else str(value).strip()
    if key in CHOICES and text not in CHOICES[key]:
        raise ValueError(f"{LABELS.get(key, key)} must be one of: {', '.join(CHOICES[key])}")
    return text


class Settings:
    def __init__(self, db: Database, box: SecretBox):
        self.db = db
        self.box = box

    def get(self, key: str) -> Any:
        if key not in DEFAULTS:
            raise KeyError(key)
        raw = self.db.scalar("SELECT value FROM settings WHERE key = ?", (key,))
        if raw is None:
            default = DEFAULTS[key]
            return dict(default) if isinstance(default, dict) else default
        value = json.loads(raw)
        if key in SECRET_KEYS and value:
            value = self.box.decrypt(value)
        return value

    def set(self, key: str, value: Any) -> None:
        if key not in DEFAULTS:
            raise KeyError(key)
        value = coerce(key, value)
        stored = self.box.encrypt(value) if key in SECRET_KEYS and value else value
        self.db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(stored)),
        )

    def update(self, values: dict[str, Any]) -> None:
        coerced = {k: coerce(k, v) for k, v in values.items()}  # validate everything first
        with self.db.transaction():
            for key, value in coerced.items():
                self.set(key, value)

    def has(self, key: str) -> bool:
        return bool(self.get(key))

    def mail_recipients(self) -> list[str]:
        raw = self.get("mail_to").replace(";", ",")
        return [addr.strip() for addr in raw.split(",") if addr.strip()]
