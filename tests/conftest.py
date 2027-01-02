"""Test fixtures: a fake Instagram Graph API, a fake S3 client and a fake SMTP sender."""

from __future__ import annotations

import io
import itertools
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from PIL import Image

from social_portal.config import Config
from social_portal.core import Portal

TOKEN = "IGAAtesttoken"            # Instagram Login token (graph.instagram.com)
FB_TOKEN = "EAAGtestsystemusertoken"  # Unified Login system-user token (graph.facebook.com)
ME = {"user_id": "17841400000000001", "username": "myshop", "name": "My Shop", "account_type": "BUSINESS"}


class FakeGraph:
    """Enough of graph.instagram.com for the portal's calls."""

    def __init__(self):
        self.valid_tokens = {TOKEN, FB_TOKEN}
        self.assigned = [{"id": ME["user_id"], "username": ME["username"], "name": ME["name"]}]
        self.conversations: dict[str, dict] = {}   # id -> {"updated_time": int, "messages": [ids newest first]}
        self.messages: dict[str, dict] = {}
        self.sent: list[dict] = []
        self.containers: dict[str, dict] = {}
        self.status_script: dict[str, list[str]] = {}   # container id -> statuses to return in turn
        self.published: list[str] = []
        self.quota = (0, 100)
        self.reject_extended_fields = False
        self.fail_next: dict[str, dict] = {}            # route key -> error body (once)
        self.calls: list[tuple[str, str, dict]] = []
        self.refresh_expires_in = 5183944
        self.reject_fields: set[str] = set()            # message fields this "API version" doesn't know
        self.own_media: dict[str, dict] = {}             # media id -> fields (the account's posts)
        self.comments: dict[str, list[dict]] = {}        # media id -> comments, newest first
        self.comments_forbidden = False
        self.comment_posts: list[tuple[str, str, str]] = []   # (kind, target id, message)
        self.hidden: dict[str, bool] = {}
        self._ids = itertools.count(1)

    # helpers for tests
    def add_message(self, conv_id: str, msg_id: str, sender: dict, recipient: dict, text: str, created: int,
                    **extra) -> None:
        conv = self.conversations.setdefault(conv_id, {"updated_time": 0, "messages": []})
        conv["messages"].insert(0, msg_id)
        conv["updated_time"] = max(conv["updated_time"], created)
        self.messages[msg_id] = {"id": msg_id, "created_time": _iso(created), "from": sender,
                                 "to": {"data": [recipient]}, "message": text, **extra}

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _error(self, status: int, code: int, message: str, subcode: int | None = None) -> httpx.Response:
        err = {"message": message, "type": "OAuthException", "code": code, "fbtrace_id": "trace"}
        if subcode:
            err["error_subcode"] = subcode
        return httpx.Response(status, json={"error": err})

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, params | body))
        if path == "/refresh_access_token":
            if "GET refresh" in self.fail_next:
                return httpx.Response(400, json={"error": self.fail_next.pop("GET refresh")})
            if params.get("access_token") not in self.valid_tokens:
                return self._error(400, 190, "Invalid OAuth access token")
            new = f"{TOKEN}-refreshed-{next(self._ids)}"
            self.valid_tokens.add(new)
            return httpx.Response(200, json={"access_token": new, "token_type": "bearer",
                                             "expires_in": self.refresh_expires_in})
        auth = request.headers.get("authorization", "").removeprefix("Bearer ")
        expected_host = "graph.facebook.com" if auth.startswith("EAA") else "graph.instagram.com"
        if request.url.host != expected_host:
            return self._error(400, 190, "Invalid OAuth access token - Cannot parse access token")
        if auth not in self.valid_tokens:
            return self._error(400, 190, "Error validating access token: Session has expired")
        unified = auth.startswith("EAA")
        parts = path.strip("/").split("/")[1:]  # drop the version
        # the account can be addressed as "me" (Instagram Login) or by its ID (both)
        if parts and parts[0] == ME["user_id"] or (parts and parts[0] == "me" and not unified):
            parts = ["@account"] + parts[1:]
        key = f"{request.method} {'/'.join(parts)}"
        for route, err in list(self.fail_next.items()):
            if key.startswith(route):
                del self.fail_next[route]
                return httpx.Response(err.get("status", 400), json={"error": err})
        fields = params.get("fields", "")
        if parts == ["me", "assigned_instagram_accounts"] and unified:
            return httpx.Response(200, json={"data": self.assigned})
        if parts == ["@account"]:
            if "followers_count" in fields:
                return httpx.Response(200, json={"followers_count": 1234, "follows_count": 50, "media_count": 77})
            if unified:  # the Facebook host has no account_type / user_id fields
                if "account_type" in fields or "user_id" in fields:
                    return self._error(400, 100, "(#100) Tried accessing nonexisting field (account_type)")
                return httpx.Response(200, json={"id": ME["user_id"], "username": ME["username"], "name": ME["name"]})
            return httpx.Response(200, json=ME)
        if parts == ["@account", "conversations"]:
            convs = sorted(self.conversations.items(), key=lambda kv: -kv[1]["updated_time"])
            data = [{"id": cid, "updated_time": _iso(c["updated_time"])} for cid, c in convs]
            return httpx.Response(200, json={"data": data[: int(params.get("limit", 25))]})
        if parts == ["@account", "messages"] and request.method == "POST":
            self.sent.append(body)
            return httpx.Response(200, json={"recipient_id": body["recipient"]["id"],
                                             "message_id": f"m_sent_{len(self.sent)}"})
        if request.method == "POST" and len(parts) == 2 and parts[1] in ("replies", "comments"):
            if self.comments_forbidden:
                return self._error(403, 10, "(#10) Application does not have permission for this action")
            self.comment_posts.append((parts[1], parts[0], body.get("message", "")))
            return httpx.Response(200, json={"id": f"new_{len(self.comment_posts)}"})
        if request.method == "POST" and len(parts) == 1 and "hide" in body:
            if self.comments_forbidden:
                return self._error(403, 10, "(#10) Application does not have permission for this action")
            self.hidden[parts[0]] = bool(body["hide"])
            return httpx.Response(200, json={"success": True})
        if len(parts) == 2 and parts[1] == "children" and parts[0] in self.own_media:
            return httpx.Response(200, json={"data": self.own_media[parts[0]].get("_children", [])[:1]})
        if len(parts) == 2 and parts[1] == "comments" and parts[0] in self.own_media:
            if self.comments_forbidden:
                return self._error(403, 10, "(#10) Application does not have permission for this action")
            items = self.comments.get(parts[0], [])
            start = int(params.get("after", "0") or 0)
            page = items[start:start + int(params.get("limit", 50))]
            body = {"data": [dict(c) for c in page]}
            if start + len(page) < len(items):
                body["paging"] = {"cursors": {"after": str(start + len(page))}, "next": "https://next"}
            return httpx.Response(200, json=body)
        if parts[:1] != ["@account"] and len(parts) == 2:
            return self._error(400, 100, f"Unsupported request on {parts[0]}")
        if len(parts) == 2 and parts[1] == "media" and request.method == "POST":
            cid = f"ct_{next(self._ids)}"
            self.containers[cid] = body
            return httpx.Response(200, json={"id": cid})
        if len(parts) == 2 and parts[1] == "media_publish":
            cid = body["creation_id"]
            self.published.append(cid)
            self.status_script[cid] = ["PUBLISHED"]
            return httpx.Response(200, json={"id": f"media_{cid}"})
        if len(parts) == 2 and parts[1] == "content_publishing_limit":
            return httpx.Response(200, json={"data": [{"quota_usage": self.quota[0],
                                                       "config": {"quota_total": self.quota[1]}}]})
        if len(parts) == 2 and parts[1] == "media":
            data = [{"id": f"media_{c}", "caption": self.containers[c].get("caption", ""),
                     "permalink": f"https://www.instagram.com/p/{c}/"} for c in reversed(self.published)]
            data += sorted(self.own_media.values(), key=lambda m: m.get("timestamp", ""), reverse=True)
            return httpx.Response(200, json={"data": data[: int(params.get("limit", 25))]})
        if len(parts) == 1:
            obj = parts[0]
            if obj in self.conversations:
                ids = self.conversations[obj]["messages"]
                return httpx.Response(200, json={"id": obj, "messages": {"data": [
                    {"id": i, "created_time": self.messages[i]["created_time"]} for i in ids]}})
            if obj in self.messages:
                if self.reject_extended_fields and "attachments" in fields:
                    return self._error(400, 100, "(#100) Tried accessing nonexisting field (attachments)")
                for name in sorted(self.reject_fields):
                    if re.search(r"[{,]" + name + r"[,}]", fields):
                        return self._error(400, 100, f"(#100) Tried accessing nonexisting field ({name}) "
                                                     "on node type (Message)")
                return httpx.Response(200, json=self.messages[obj])
            if obj in self.own_media:
                return httpx.Response(200, json=self.own_media[obj])
            if obj.isdigit():
                return self._error(400, 100, f"Unsupported get request. Object with ID '{obj}' does not exist, "
                                             "cannot be loaded due to missing permissions")
            if obj in self.containers:
                script = self.status_script.get(obj) or ["FINISHED"]
                status = script.pop(0) if len(script) > 1 else script[0]
                return httpx.Response(200, json={"status_code": status, "status": status, "id": obj})
            if obj.startswith("media_"):
                return httpx.Response(200, json={"id": obj, "permalink": f"https://www.instagram.com/p/{obj}/"})
        return self._error(404, 803, f"Unknown path {key}")


def _iso(ts: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def jpeg_bytes(size=(800, 1000), color=(30, 120, 200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return out.getvalue()


class FakeCDN:
    """Instagram's media servers: url -> (status, content type, body) or a redirect."""

    def __init__(self):
        self.files: dict[str, tuple[int, str, bytes]] = {}
        self.redirects: dict[str, str] = {}
        self.requests: list[str] = []

    def add(self, url: str, body: bytes, content_type: str = "image/jpeg", status: int = 200) -> str:
        self.files[url] = (status, content_type, body)
        return url

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if url in self.redirects:
            return httpx.Response(302, headers={"location": self.redirects[url]})
        if url not in self.files:
            return httpx.Response(404, text="not found")
        status, ctype, body = self.files[url]
        return httpx.Response(status, headers={"content-type": ctype}, content=body)


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.fail_upload = False

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        if self.fail_upload:
            raise RuntimeError("network down")
        self.objects[key] = Path(path).read_bytes()

    def generate_presigned_url(self, op, Params, ExpiresIn):
        return f"https://bucket.example/{Params['Key']}?X-Amz-Expires={ExpiresIn}&X-Amz-Signature=abc"

    def delete_objects(self, Bucket, Delete):
        for obj in Delete["Objects"]:
            self.objects.pop(obj["Key"], None)
            self.deleted.append(obj["Key"])
        return {}


class FakeSMTP:
    def __init__(self):
        self.sent: list[dict] = []
        self.fail = False

    def __call__(self, cfg, subject, text, html=None, timeout=30, headers=None, images=None):
        from social_portal.mailer import MailError

        if self.fail:
            raise MailError("SMTPAuthenticationError: bad password")
        self.sent.append({"to": cfg.mail_to, "subject": subject, "text": text, "html": html,
                          "headers": dict(headers or {}), "images": list(images or [])})


@pytest.fixture
def graph():
    return FakeGraph()


@pytest.fixture
def s3():
    return FakeS3()


@pytest.fixture
def cdn():
    return FakeCDN()


@pytest.fixture
def smtp():
    return FakeSMTP()


@pytest.fixture
def portal(tmp_path, graph, s3, smtp, cdn):
    p = Portal(Config(data_dir=tmp_path / "data", workers=False))
    p.ig_transport = graph.transport()
    p.http_transport = cdn.transport()
    p.ig_min_interval = 0
    p.s3_client = s3
    p.smtp_send = smtp
    return p


def configure(portal: Portal, email: bool = True, storage: bool = True, token: bool = True) -> None:
    s = portal.settings
    values = {"timezone": "Europe/Madrid", "portal_url": "https://10.0.0.50", "notify_delay": 0}
    if token:
        values |= {"ig_token": TOKEN, "ig_user_id": ME["user_id"], "ig_username": ME["username"],
                   "ig_token_status": "ok", "ig_token_saved_at": 1, "ig_token_expires_at": 2_000_000_000}
    if email:
        values |= {"smtp_host": "smtp.example.com", "mail_from": "portal@example.com", "mail_to": "me@example.com"}
    if storage:
        values |= {"s3_bucket": "bucket", "s3_access_key": "key", "s3_secret_key": "secret"}
    s.update(values)


@pytest.fixture
def image_file(tmp_path):
    def make(name="photo.png", size=(1080, 1350), mode="RGB", color=(200, 80, 40)):
        path = tmp_path / name
        Image.new(mode, size, color if mode == "RGB" else color + (128,)).save(path)
        return path
    return make


@pytest.fixture
def video_file(tmp_path):
    def make(name="clip.mp4", seconds=4, size="1080x1920", vcodec="libx264", acodec="aac", extra=()):
        path = tmp_path / name
        cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=30",
               "-f", "lavfi", "-i", "sine=frequency=440", "-t", str(seconds), "-c:v", vcodec, "-pix_fmt", "yuv420p"]
        cmd += (["-c:a", acodec] if acodec else ["-an"]) + list(extra) + [str(path)]
        subprocess.run(cmd, check=True, capture_output=True)
        return path
    return make


def form_body(query: str) -> dict:
    return {k: v[0] for k, v in parse_qs(query).items()}
