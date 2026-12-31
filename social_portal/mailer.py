"""Sending email through an existing account's SMTP server."""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .settings import Settings


class MailError(Exception):
    pass


@dataclass
class SmtpSettings:
    host: str
    port: int
    security: str  # starttls | ssl | none
    user: str
    password: str
    mail_from: str
    mail_to: list[str]

    @classmethod
    def from_settings(cls, s: Settings) -> SmtpSettings:
        return cls(s.get("smtp_host"), s.get("smtp_port"), s.get("smtp_security"), s.get("smtp_user"),
                   s.get("smtp_password"), s.get("mail_from"), s.mail_recipients())

    @property
    def configured(self) -> bool:
        return bool(self.host and self.mail_from and self.mail_to)


def build_message(cfg: SmtpSettings, subject: str, text: str, html: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.mail_from
    msg["To"] = ", ".join(cfg.mail_to)
    msg["Date"] = formatdate(localtime=True)
    domain = cfg.mail_from.rsplit("@", 1)[-1].strip(" >") if "@" in cfg.mail_from else None
    msg["Message-ID"] = make_msgid(domain=domain or None)
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


def send(cfg: SmtpSettings, subject: str, text: str, html: str | None = None, timeout: float = 30) -> None:
    """Blocking; call it from a thread."""
    if not cfg.configured:
        raise MailError("email isn't set up - fill in Settings > Email")
    msg = build_message(cfg, subject, text, html)
    context = ssl.create_default_context()
    try:
        if cfg.security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=timeout, context=context)
        else:
            server = smtplib.SMTP(cfg.host, cfg.port, timeout=timeout)
        with server:
            server.ehlo()
            if cfg.security == "starttls":
                server.starttls(context=context)
                server.ehlo()
            if cfg.user:
                server.login(cfg.user, cfg.password)
            server.send_message(msg)
    except (smtplib.SMTPException, OSError) as exc:
        raise MailError(f"{type(exc).__name__}: {exc}") from exc


def template_env(templates_dir: Path) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(templates_dir / "email")),
        autoescape=select_autoescape(enabled_extensions=("html",), default_for_string=False),
        trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True,
    )
    return env
