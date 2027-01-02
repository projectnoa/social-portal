"""Command line: `social-portal serve|init|setup-code|reset-password|status`."""

from __future__ import annotations

import argparse
import logging
import sys

from . import __version__
from .config import load_config


def _portal():
    from .core import Portal

    return Portal(load_config())


def cmd_serve(_args) -> int:
    import uvicorn

    from .web import create_app

    config = load_config()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    app = create_app(config)
    uvicorn.run(app, host=config.host, port=config.port, log_level="info", proxy_headers=False,
                ssl_certfile=config.tls_cert or None, ssl_keyfile=config.tls_key or None,
                server_header=False, date_header=False)
    return 0


def cmd_init(_args) -> int:
    portal = _portal()
    print(f"data in {portal.config.data_dir} (database schema v{portal.db.schema_version})")
    return 0


def cmd_setup_code(_args) -> int:
    code = _portal().setup_code()
    print(code if code else "already set up (use 'social-portal reset-password' to set a new password)")
    return 0


def cmd_reset_password(_args) -> int:
    portal = _portal()
    portal.settings.set("admin_password_hash", "")
    portal.clear_setup_code()
    code = portal.setup_code()
    portal.record("auth", "Portal password reset from the command line", "warn")
    print("Password cleared. Open the portal and use this setup code to choose a new one:")
    print(f"    {code}")
    return 0


def cmd_status(_args) -> int:
    from .timeutil import ago, fmt

    portal = _portal()
    s = portal.settings
    tz = portal.tz
    print(f"social-portal {__version__}  data: {portal.config.data_dir}")
    password = "yes" if s.get("admin_password_hash") else f"no - setup code: {portal.setup_code()}"
    print(f"  password set     : {password}")
    print(f"  instagram        : {'@' + s.get('ig_username') if s.get('ig_token') else 'not connected'}"
          f" {s.get('ig_token_status') or ''}")
    if s.get("ig_token"):
        kind = "Unified login" if s.get("ig_api") == "facebook" else "Instagram login"
        expires = fmt(s.get("ig_token_expires_at"), tz) if s.get("ig_token_expires_at") else "doesn't expire"
        print(f"  token            : {kind}, expires: {expires}")
    print(f"  last inbox check : {ago(s.get('dm_last_ok_at'))}"
          + (f" (failing: {s.get('dm_last_error')})" if s.get("dm_last_error") else ""))
    print(f"  email            : {'configured' if portal.email_configured() else 'not set up'}"
          + (f" (last error: {s.get('email_last_error')})" if s.get("email_last_error") else ""))
    print(f"  storage          : {'configured' if portal.storage_configured() else 'not set up'}")
    if s.get("engagement_enabled"):
        comments = {"ok": "comments readable", "no_permission": "counts only - token lacks instagram_manage_comments",
                    "": "comments not read yet"}[s.get("engagement_comments")]
        print(f"  likes & comments : last checked {ago(s.get('engagement_last_ok_at'))}, {comments}"
              + (f" (failing: {s.get('engagement_last_error')})" if s.get("engagement_last_error") else ""))
    else:
        print("  likes & comments : off")
    counts = portal.db.query("SELECT status, COUNT(*) AS n FROM posts GROUP BY status")
    print("  posts            : " + (", ".join(f"{r['n']} {r['status']}" for r in counts) or "none"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="social-portal", description="Self-hosted Instagram inbox and scheduler")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func, text in (
        ("serve", cmd_serve, "run the web portal and background jobs"),
        ("init", cmd_init, "create the data folder and database"),
        ("setup-code", cmd_setup_code, "print the first-login setup code"),
        ("reset-password", cmd_reset_password, "forget the portal password and print a new setup code"),
        ("status", cmd_status, "show connection and job status"),
    ):
        sub.add_parser(name, help=text).set_defaults(func=func)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
