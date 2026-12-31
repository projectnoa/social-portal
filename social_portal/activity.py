"""The activity log shown in the portal and summarised in the digest email."""

from __future__ import annotations

import logging

from .db import Database
from .timeutil import now

log = logging.getLogger("social_portal")

LEVELS = ("info", "warn", "error")


def record(db: Database, kind: str, message: str, level: str = "info", link: str | None = None) -> None:
    if level not in LEVELS:
        level = "info"
    db.execute("INSERT INTO activity (at, kind, level, message, link) VALUES (?, ?, ?, ?, ?)",
               (now(), kind, level, message, link))
    {"info": log.info, "warn": log.warning, "error": log.error}[level]("%s: %s", kind, message)


def recent(db: Database, limit: int = 50, level: str | None = None, kind: str | None = None,
           since: int | None = None):
    sql = "SELECT * FROM activity WHERE 1 = 1"
    params: list = []
    if level:
        sql += " AND level = ?"
        params.append(level)
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    if since:
        sql += " AND at >= ?"
        params.append(since)
    sql += " ORDER BY at DESC, id DESC LIMIT ?"
    params.append(limit)
    return db.query(sql, params)


def kinds(db: Database) -> list[str]:
    return [r[0] for r in db.query("SELECT DISTINCT kind FROM activity ORDER BY kind")]


def prune(db: Database, keep_days: int = 400) -> int:
    cur = db.execute("DELETE FROM activity WHERE at < ?", (now() - keep_days * 86400,))
    return cur.rowcount
