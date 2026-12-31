import pytest

from conftest import configure
from social_portal import storage
from social_portal.storage import StorageError, detect_aws_region, needs_region_lookup


class Head:
    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {}


def test_region_lookup(monkeypatch):
    answers = {"in-ohio": Head(301, {"x-amz-bucket-region": "us-east-2"}),
               "private": Head(403, {"x-amz-bucket-region": "eu-west-1"}),
               "missing": Head(404), "proxied": Head(403)}
    monkeypatch.setattr(storage.httpx, "head", lambda url, timeout: answers[url.rsplit("/", 1)[1]])
    assert detect_aws_region("in-ohio") == "us-east-2"
    assert detect_aws_region("private") == "eu-west-1"
    with pytest.raises(StorageError, match="no bucket"):
        detect_aws_region("missing")
    with pytest.raises(StorageError, match="enter it under Region"):
        detect_aws_region("proxied")


def test_when_to_look_up():
    assert needs_region_lookup("", "auto") and needs_region_lookup("", "")
    assert not needs_region_lookup("", "us-east-1")
    assert not needs_region_lookup("https://abc.r2.cloudflarestorage.com", "auto")


def test_portal_remembers_the_detected_region(portal, monkeypatch):
    configure(portal)
    portal.settings.set("s3_region", "auto")
    portal.s3_client = None
    monkeypatch.setattr(storage.httpx, "head", lambda url, timeout: Head(301, {"x-amz-bucket-region": "ca-central-1"}))
    store = portal.storage()
    assert store.cfg.region == "ca-central-1" and portal.settings.get("s3_region") == "ca-central-1"
    url = store.url_for("social-portal-tmp/x.jpg")
    assert "bucket.s3.ca-central-1.amazonaws.com" in url or "s3.ca-central-1.amazonaws.com" in url
