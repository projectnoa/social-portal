import re

import pytest
from fastapi.testclient import TestClient

from conftest import ME, TOKEN, configure
from social_portal.timeutil import now
from social_portal.web import create_app

PASSWORD = "correct horse battery"


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture
def client(portal):
    with TestClient(create_app(portal.config, portal)) as c:
        yield c


def set_up(client, portal):
    page = client.get("/setup")
    code = portal.setup_code()
    r = client.post("/setup", data={"csrf": csrf_of(page.text), "code": code, "password": PASSWORD,
                                    "confirm": PASSWORD, "timezone": "America/Toronto"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings"
    return csrf_of(client.get("/settings").text)


def test_first_run_flow(client, portal):
    assert client.get("/", follow_redirects=False).headers["location"] == "/setup"
    page = client.get("/setup")
    bad = client.post("/setup", data={"csrf": csrf_of(page.text), "code": "WRONG-CODE-0000", "password": PASSWORD,
                                      "confirm": PASSWORD})
    assert bad.status_code == 400 and "setup code is wrong" in bad.text
    set_up(client, portal)
    assert portal.settings.get("timezone") == "America/Toronto"
    assert portal.settings.get("portal_url") == "http://testserver"
    assert not portal.config.setup_code_path.exists()
    assert client.get("/setup", follow_redirects=False).headers["location"] == "/login"


def test_login_logout_and_csrf(client, portal):
    csrf = set_up(client, portal)
    client.post("/logout", data={"csrf": csrf})
    assert client.get("/inbox", follow_redirects=False).headers["location"] == "/login?next=/inbox"
    page = client.get("/login")
    r = client.post("/login", data={"csrf": csrf_of(page.text), "password": "nope", "next": "/inbox"})
    assert r.status_code == 401
    r = client.post("/login", data={"csrf": csrf_of(page.text), "password": PASSWORD, "next": "//evil.example"},
                    follow_redirects=False)
    assert r.headers["location"] == "/"
    # no token, no post
    r = client.post("/settings/general", data={"timezone": "UTC"})
    assert r.status_code == 400 and "expired" in r.text


def test_security_headers(client, portal):
    set_up(client, portal)
    r = client.get("/")
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "script-src 'self';" in csp
    assert "img-src 'self' data: blob: https:" in csp       # local previews of chosen photos
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"


def test_new_post_page_loads_the_editor(client, portal):
    set_up(client, portal)
    page = client.get("/posts/new").text
    assert '<script src="/static/editor.js' in page and "data-cover-input" in page
    assert page.index("/static/editor.js") < page.index("/static/app.js")   # deferred scripts run in order
    script = client.get("/static/editor.js")
    assert script.status_code == 200 and "window.PhotoEditor" in script.text
    assert '<script src="/static/editor.js' not in client.get("/").text


def test_connect_instagram_and_settings(client, portal, graph):
    csrf = set_up(client, portal)
    r = client.post("/settings/instagram", data={"csrf": csrf, "ig_token": f" {TOKEN}\n", "action": "save"})
    assert "Connected as @myshop" in r.text
    assert portal.settings.get("ig_user_id") == ME["user_id"] and portal.settings.get("ig_token") == TOKEN
    r = client.post("/settings/instagram", data={"csrf": csrf, "ig_token": "bad", "action": "save"})
    assert "Instagram said" in r.text and portal.settings.get("ig_token") == TOKEN
    # secrets: empty field keeps the saved value
    client.post("/settings/email", data={"csrf": csrf, "smtp_host": "smtp.fastmail.com", "smtp_port": "465",
                                         "smtp_security": "ssl", "smtp_user": "me", "smtp_password": "app-pass",
                                         "mail_from": "me@fastmail.com", "mail_to": "me@fastmail.com"})
    client.post("/settings/email", data={"csrf": csrf, "smtp_host": "smtp.fastmail.com", "smtp_port": "465",
                                         "smtp_security": "ssl", "smtp_user": "me", "smtp_password": "",
                                         "mail_from": "me@fastmail.com", "mail_to": "me@fastmail.com"})
    assert portal.settings.get("smtp_password") == "app-pass"
    page = client.get("/settings").text
    assert "app-pass" not in page and TOKEN not in page
    r = client.post("/settings/digest", data={"csrf": csrf, "digest_frequency": "monthly", "digest_weekday": "0",
                                              "digest_monthday": "40", "digest_hour": "9"})
    assert "The day of the month must be between 1 and 28" in r.text


def test_test_email_and_storage(client, portal, smtp, s3, monkeypatch):
    csrf = set_up(client, portal)
    configure(portal)
    r = client.post("/settings/email", data={"csrf": csrf, "action": "test", "smtp_host": "smtp.example.com",
                                             "smtp_port": "587", "smtp_security": "starttls",
                                             "mail_from": "portal@example.com", "mail_to": "me@example.com"})
    assert "Test email handed to smtp.example.com" in r.text and smtp.sent[-1]["subject"] == "Social portal test email"

    class Response:
        status_code = 200

        def __init__(self, text):
            self.text = text

    def fake_get(url, **kw):
        key = url.split("bucket.example/")[1].split("?")[0]
        return Response(s3.objects[key].decode())
    monkeypatch.setattr("social_portal.storage.httpx.get", fake_get)
    r = client.post("/settings/storage", data={"csrf": csrf, "action": "test", "s3_bucket": "bucket",
                                               "s3_access_key": "k", "s3_secret_key": "s", "s3_region": "auto",
                                               "s3_prefix": "tmp/", "s3_url_expiry": "3600"})
    assert "Storage works" in r.text and s3.objects == {}


def test_new_post_upload_and_edit(client, portal, image_file):
    csrf = set_up(client, portal)
    configure(portal)
    with open(image_file(), "rb") as fh:
        r = client.post("/posts/new", data={"csrf": csrf, "kind": "image", "caption": "Hi #there",
                                            "alt_text": "red", "when": "schedule",
                                            "scheduled_local": "2099-05-01T10:00"},
                        files=[("files", ("photo.png", fh, "image/png"))], follow_redirects=False)
    assert r.status_code == 303
    post_id = int(r.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/posts/{post_id}").text
    assert "Hi #there" in page and "scheduled" in page
    media_id = portal.db.scalar("SELECT id FROM post_media WHERE post_id = ?", (post_id,))
    assert client.get(f"/media/{media_id}/thumb").headers["content-type"] == "image/jpeg"
    assert portal.db.scalar("SELECT alt_text FROM post_media WHERE id = ?", (media_id,)) == "red"
    r = client.post(f"/posts/{post_id}", data={"csrf": csrf, "action": "to_draft", "caption": "changed",
                                               f"alt_{media_id}": "red square"})
    assert "Moved to drafts" in r.text
    assert portal.db.scalar("SELECT status FROM posts WHERE id = ?", (post_id,)) == "draft"
    # wrong shape (the browser normally stops this first): refused, nothing cropped or stored
    with open(image_file("tall.png", size=(1080, 1920)), "rb") as fh:
        r = client.post("/posts/new", data={"csrf": csrf, "kind": "image", "when": "draft"},
                        files=[("files", ("tall.png", fh, "image/png"))])
    assert r.status_code == 400 and "choose the crop with Edit" in r.text
    assert portal.db.scalar("SELECT COUNT(*) FROM posts") == 1
    r = client.post(f"/posts/{post_id}", data={"csrf": csrf, "action": "delete"}, follow_redirects=False)
    assert r.status_code == 303 and portal.db.scalar("SELECT COUNT(*) FROM posts") == 0


def test_scheduling_needs_storage(client, portal, image_file):
    csrf = set_up(client, portal)
    configure(portal, storage=False)
    with open(image_file(), "rb") as fh:
        r = client.post("/posts/new", data={"csrf": csrf, "kind": "image", "when": "now"},
                        files=[("files", ("photo.png", fh, "image/png"))])
    assert r.status_code == 400 and "storage bucket" in r.text


def test_inbox_and_reply(client, portal, graph):
    csrf = set_up(client, portal)
    configure(portal)
    t = now()
    portal.db.execute("INSERT INTO conversations (id, peer_id, peer_username, last_inbound_at, last_message_at, "
                      "last_snippet, unread) VALUES ('c_1', '9001', 'alice', ?, ?, 'Hi there', 1)", (t - 60, t - 60))
    portal.db.execute("INSERT INTO messages (id, conversation_id, direction, sender_username, text, created_at, "
                      "detected_at, notified) VALUES ('m_1', 'c_1', 'in', 'alice', 'Hi <b>there</b>', ?, ?, 1)",
                      (t - 60, t - 60))
    inbox = client.get("/inbox").text
    assert "@alice" in inbox and 'class="badge">1<' in inbox
    convo = client.get("/inbox/c_1").text
    assert "Hi &lt;b&gt;there&lt;/b&gt;" in convo   # message text is escaped
    assert portal.db.scalar("SELECT unread FROM conversations WHERE id = 'c_1'") == 0
    r = client.post("/inbox/c_1/reply", data={"csrf": csrf, "text": "Hello!"})
    assert "Sent." in r.text and graph.sent[0]["message"]["text"] == "Hello!"
    portal.db.execute("UPDATE conversations SET last_inbound_at = ? WHERE id = 'c_1'", (t - 30 * 3600,))
    r = client.post("/inbox/c_1/reply", data={"csrf": csrf, "text": "late"})
    assert r.status_code == 400 and "24 hours" in r.text


def test_media_and_pages_need_login(client, portal):
    set_up(client, portal)
    client.cookies.clear()
    for path in ("/", "/inbox", "/posts", "/posts/new", "/settings", "/activity", "/media/1/file"):
        assert client.get(path, follow_redirects=False).status_code == 303
    assert client.get("/healthz").json()["ok"] is True


def test_settings_accept_a_unified_login_token(client, portal, graph):
    from conftest import FB_TOKEN

    csrf = set_up(client, portal)
    r = client.post("/settings/instagram", data={"csrf": csrf, "ig_token": FB_TOKEN, "ig_account_id": "",
                                                 "action": "save"})
    assert "Connected as @myshop" in r.text
    page = client.get("/settings").text
    assert "Unified login (system user)" in page and "doesn't expire" in page and "Renew token now" not in page
    r = client.post("/settings/instagram", data={"csrf": csrf, "action": "refresh"})
    assert "nothing to renew" in r.text
    assert "doesn't expire" in client.get("/").text
    graph.assigned.append({"id": "2", "username": "second"})
    r = client.post("/settings/instagram", data={"csrf": csrf, "ig_token": FB_TOKEN, "action": "save"})
    assert "several Instagram accounts" in r.text


def test_free_mail_sender_warning(client, portal):
    csrf = set_up(client, portal)
    r = client.post("/settings/email", data={"csrf": csrf, "smtp_host": "smtp-relay.brevo.com", "smtp_port": "587",
                                             "smtp_security": "starttls", "mail_from": "Juan <juan@gmail.com>",
                                             "mail_to": "juan@gmail.com"})
    assert "only accepts its addresses from its own servers" in r.text
    r = client.post("/settings/email", data={"csrf": csrf, "smtp_host": "smtp.gmail.com", "smtp_port": "587",
                                             "smtp_security": "starttls", "mail_from": "juan@gmail.com",
                                             "mail_to": "juan@gmail.com"})
    assert "only accepts" not in r.text


def test_mark_as_seen_and_undo(client, portal):
    csrf = set_up(client, portal)
    configure(portal)
    t = now()
    portal.db.execute("INSERT INTO conversations (id, peer_id, peer_username, last_inbound_at, last_message_at, "
                      "last_snippet, unread) VALUES ('c_1', '9001', 'alice', ?, ?, 'thanks!', 1)", (t - 60, t - 60))
    assert "/inbox/c_1/seen" in client.get("/").text
    r = client.post("/inbox/c_1/seen", data={"csrf": csrf}, headers={"referer": "http://testserver/"})
    assert r.url.path == "/" and "marked as seen" in r.text and "/inbox/c_1/seen" not in r.text
    assert 'class="state seen"' in client.get("/inbox").text
    page = client.get("/inbox/c_1").text
    assert "Marked as seen" in page and "/inbox/c_1/unseen" in page
    client.post("/inbox/c_1/unseen", data={"csrf": csrf})
    assert "/inbox/c_1/seen" in client.get("/").text


def test_answer_by_email_settings(client, portal, monkeypatch):
    from social_portal import mailbox

    csrf = set_up(client, portal)
    configure(portal)
    portal.settings.update({"smtp_host": "smtp.gmail.com", "smtp_user": "portal@gmail.com", "smtp_password": "pw"})
    page = client.get("/settings").text
    assert "Answer by email" in page and "imap.gmail.com" in page
    seen = {}
    monkeypatch.setattr(mailbox, "check", lambda cfg: seen.setdefault("cfg", cfg) and 12)
    r = client.post("/settings/replies", data={"csrf": csrf, "replies_enabled": "on", "imap_port": "993",
                                               "imap_security": "ssl", "imap_folder": "INBOX",
                                               "reply_require_auth": "on", "reply_confirm": "on", "action": "test"})
    assert "Mailbox works" in r.text and seen["cfg"].host == "imap.gmail.com" and seen["cfg"].password == "pw"
    assert portal.settings.get("replies_enabled") is True
    r = client.post("/settings/replies", data={"csrf": csrf, "replies_enabled": "on", "imap_port": "993",
                                               "imap_security": "ssl", "imap_folder": "INBOX"})
    assert "Sender verification is off" in r.text


def test_editable_copy_of_a_heic_photo(client, portal, tmp_path):
    from pillow_heif import register_heif_opener
    from PIL import Image

    register_heif_opener()
    csrf = set_up(client, portal)
    heic = tmp_path / "IMG_0001.HEIC"
    Image.new("RGB", (3000, 4000), (10, 120, 200)).save(heic)
    with open(heic, "rb") as fh:
        r = client.post("/posts/editable", data={"csrf": csrf}, files=[("file", ("IMG_0001.HEIC", fh, "image/heic"))])
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    import io
    copy = Image.open(io.BytesIO(r.content))
    assert copy.format == "JPEG" and copy.size == (1920, 2560)          # same shape, scaled for editing
    assert portal.db.scalar("SELECT COUNT(*) FROM posts") == 0          # nothing stored
    bad = client.post("/posts/editable", data={"csrf": csrf}, files=[("file", ("x.heic", b"nope", "image/heic"))])
    assert bad.status_code == 400 and "an image the portal can read" in bad.text
    assert client.post("/posts/editable", files=[("file", ("x.jpg", b"x", "image/jpeg"))]).status_code == 400
