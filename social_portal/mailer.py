"""Sending email through an existing account's SMTP server."""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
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


def build_message(cfg: SmtpSettings, subject: str, text: str, html: str | None = None,
                  headers: dict[str, str] | None = None,
                  images: list[tuple[str, bytes]] | None = None) -> EmailMessage:
    """images: (content id, JPEG bytes) shown in the HTML part as <img src="cid:...">."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.mail_from
    msg["To"] = ", ".join(cfg.mail_to)
    msg["Date"] = formatdate(localtime=True)
    domain = cfg.mail_from.rsplit("@", 1)[-1].strip(" >") if "@" in cfg.mail_from else None
    msg["Message-ID"] = make_msgid(domain=domain or None)
    for name, value in (headers or {}).items():
        if value:
            del msg[name]
            msg[name] = value
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
        html_part = msg.get_payload()[-1]
        for cid, data in images or []:
            html_part.add_related(data, maintype="image", subtype="jpeg", cid=f"<{cid}>",
                                  filename=f"{cid}.jpg", disposition="inline")
    return msg


def send(cfg: SmtpSettings, subject: str, text: str, html: str | None = None, timeout: float = 30,
         headers: dict[str, str] | None = None, images: list[tuple[str, bytes]] | None = None) -> None:
    """Blocking; call it from a thread."""
    if not cfg.configured:
        raise MailError("email isn't set up - fill in Settings > Email")
    msg = build_message(cfg, subject, text, html, headers, images)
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


# Free mailbox providers publish strict DMARC policies, so mail "from" them is only accepted
# when it really leaves through their own servers. Sending services (Brevo, Mailgun, SES...)
# replace such From addresses or the mail is rejected / filtered as spam.
FREE_PROVIDERS: dict[str, tuple[str, ...]] = {
    "gmail.com": ("gmail.com", "googlemail.com"), "googlemail.com": ("gmail.com", "googlemail.com"),
    "outlook.com": ("outlook.com", "office365.com"), "hotmail.com": ("outlook.com", "office365.com"),
    "live.com": ("outlook.com", "office365.com"), "msn.com": ("outlook.com", "office365.com"),
    "icloud.com": ("mail.me.com",), "me.com": ("mail.me.com",), "mac.com": ("mail.me.com",),
    "yahoo.com": ("yahoo.com",), "ymail.com": ("yahoo.com",), "aol.com": ("aol.com",),
    "proton.me": ("protonmail.ch", "proton.me"), "protonmail.com": ("protonmail.ch", "proton.me"),
    "pm.me": ("protonmail.ch", "proton.me"), "gmx.com": ("gmx.com", "gmx.net"), "gmx.net": ("gmx.com", "gmx.net"),
}


def sender_domain(mail_from: str) -> str:
    _, addr = parseaddr(mail_from)
    return addr.rsplit("@", 1)[-1].lower().strip() if "@" in addr else ""


def free_sender_warning(mail_from: str, smtp_host: str) -> str | None:
    """A From address at a free provider, sent through someone else's server, rarely arrives."""
    domain = sender_domain(mail_from)
    hosts = FREE_PROVIDERS.get(domain)
    host = (smtp_host or "").lower().strip()
    if not hosts or any(host == h or host.endswith("." + h) for h in hosts):
        return None
    if domain in ("proton.me", "protonmail.com", "pm.me") and host.replace(".", "").isdigit():
        return None  # Proton Mail Bridge on the local network
    return (f"The From address is at {domain} but the mail goes out through {host}. {domain} only accepts "
            "its addresses from its own servers, so these emails are usually rejected or end up in spam "
            "(sending services like Brevo also swap such addresses). Use an address at your own domain "
            f"that's authenticated with your provider, or send through {domain}'s own SMTP server with an "
            "app password.")


def template_env(templates_dir: Path) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(templates_dir / "email")),
        autoescape=select_autoescape(enabled_extensions=("html",), default_for_string=False),
        trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True,
    )
    return env
