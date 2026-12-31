import pytest
from cryptography.fernet import Fernet

from social_portal.instagram import GraphError
from social_portal.security import (LoginThrottle, SecretBox, codes_match, hash_password, new_setup_code,
                                    verify_password)
from social_portal.settings import Settings
from social_portal.timeutil import parse_graph_time, parse_local_input, zone


def test_password_hashing():
    stored = hash_password("correct horse battery")
    assert stored.startswith("scrypt$")
    assert verify_password("correct horse battery", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("x", "garbage")


def test_secrets_are_encrypted_at_rest(portal):
    portal.settings.set("smtp_password", "hunter2-app-password")
    raw = portal.db.scalar("SELECT value FROM settings WHERE key = 'smtp_password'")
    assert "hunter2" not in raw
    assert portal.settings.get("smtp_password") == "hunter2-app-password"
    # a different key can't read it
    other = Settings(portal.db, SecretBox(Fernet.generate_key()))
    with pytest.raises(ValueError):
        other.get("smtp_password")


def test_settings_validation(portal):
    s = portal.settings
    with pytest.raises(ValueError):
        s.set("poll_interval", 5)
    with pytest.raises(ValueError):
        s.set("digest_frequency", "hourly")
    with pytest.raises(KeyError):
        s.set("nope", 1)
    s.update({"notify_new_dm": "on", "digest_hour": "7"})
    assert s.get("notify_new_dm") is True and s.get("digest_hour") == 7
    # a bad value in a batch changes nothing
    with pytest.raises(ValueError):
        s.update({"digest_hour": 8, "reminder_hours": 99})
    assert s.get("digest_hour") == 7
    s.set("mail_to", "a@example.com; b@example.com,")
    assert s.mail_recipients() == ["a@example.com", "b@example.com"]


def test_setup_codes_and_throttle():
    code = new_setup_code()
    assert len(code) == 14 and code.count("-") == 2
    assert codes_match(code.lower().replace("-", " "), code)
    assert not codes_match("AAAA-BBBB-CCCC", code)
    t = LoginThrottle()
    for _ in range(5):
        assert t.wait_seconds("ip", now=100) == 0
        t.failed("ip", now=100)
    assert t.wait_seconds("ip", now=100) == 15
    t.failed("ip", now=100)
    assert t.wait_seconds("ip", now=100) == 30
    t.succeeded("ip")
    assert t.wait_seconds("ip", now=100) == 0


def test_time_parsing():
    assert parse_graph_time("2022-07-12T19:11:07+0000") == 1657653067
    assert parse_graph_time(1657653067) == 1657653067
    assert parse_graph_time("1657653067") == 1657653067
    assert parse_graph_time("") == 0
    madrid = zone("Europe/Madrid")
    assert parse_local_input("2026-07-01T09:00", madrid) == 1782889200  # 07:00 UTC in summer
    assert zone("Not/AZone").key == "UTC"


def test_graph_error_classification():
    expired = GraphError.from_response(400, {"error": {"message": "Session has expired", "code": 190}})
    assert expired.token_invalid and not expired.transient
    busy = GraphError.from_response(400, {"error": {"message": "x", "code": 9007, "error_subcode": 2207027}})
    assert busy.transient
    limited = GraphError.from_response(400, {"error": {"message": "x", "code": 4}})
    assert limited.rate_limited and limited.transient
    assert "error 9007/2207027" in str(busy)
    assert GraphError.from_response(502, None, "Bad gateway").transient
