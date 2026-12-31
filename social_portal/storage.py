"""Temporary public links for media. Meta downloads every image and video from a public URL
when a post is published, so each file is uploaded to an S3-compatible bucket (Cloudflare R2,
AWS S3, Backblaze B2...) just before publishing and deleted right after."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path

import httpx

from .settings import Settings


class StorageError(Exception):
    pass


def detect_aws_region(bucket: str, timeout: float = 10) -> str:
    """Ask AWS where a bucket lives. S3 answers with an x-amz-bucket-region header even
    without credentials (status 200, 301 or 403); a missing bucket gives 404."""
    try:
        response = httpx.head(f"https://s3.amazonaws.com/{bucket}", timeout=timeout)
    except httpx.HTTPError as exc:
        raise StorageError(f"couldn't reach AWS to look up the bucket's region: {exc}") from exc
    region = response.headers.get("x-amz-bucket-region", "")
    if region:
        return region
    if response.status_code == 404:
        raise StorageError(f"AWS says there is no bucket called '{bucket}' - check the name")
    raise StorageError(f"couldn't find out which AWS region bucket '{bucket}' is in (HTTP {response.status_code}) - "
                       "enter it under Region, e.g. us-east-1")


def needs_region_lookup(endpoint: str, region: str) -> bool:
    """AWS (no endpoint) with no real region; "auto" only means something to Cloudflare R2."""
    return not endpoint and region.strip().lower() in ("", "auto")


@dataclass
class S3Settings:
    endpoint: str
    region: str
    bucket: str
    access_key: str
    secret_key: str
    prefix: str
    public_base_url: str
    url_expiry: int

    @classmethod
    def from_settings(cls, s: Settings) -> S3Settings:
        return cls(
            endpoint=s.get("s3_endpoint"), region=s.get("s3_region"), bucket=s.get("s3_bucket"),
            access_key=s.get("s3_access_key"), secret_key=s.get("s3_secret_key"),
            prefix=s.get("s3_prefix"), public_base_url=s.get("s3_public_base_url"),
            url_expiry=s.get("s3_url_expiry"),
        )

    @property
    def configured(self) -> bool:
        return bool(self.bucket and self.access_key and self.secret_key)


class S3Storage:
    def __init__(self, cfg: S3Settings, client=None):
        if not cfg.configured:
            raise StorageError("storage isn't set up - add the bucket details in Settings > Storage")
        self.cfg = cfg
        self._client = client or self._make_client(cfg)

    @staticmethod
    def _make_client(cfg: S3Settings):
        import boto3
        from botocore.config import Config

        return boto3.client(
            "s3",
            endpoint_url=cfg.endpoint or None,
            region_name=cfg.region or ("auto" if cfg.endpoint else "us-east-1"),
            aws_access_key_id=cfg.access_key,
            aws_secret_access_key=cfg.secret_key,
            config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"},
                          s3={"addressing_style": "path" if cfg.endpoint else "virtual"}),
        )

    def new_key(self, suffix: str) -> str:
        prefix = self.cfg.prefix.strip("/")
        name = f"{secrets.token_urlsafe(24)}{suffix}"
        return f"{prefix}/{name}" if prefix else name

    def upload(self, path: Path, content_type: str) -> str:
        key = self.new_key(path.suffix.lower())
        try:
            self._client.upload_file(str(path), self.cfg.bucket, key,
                                     ExtraArgs={"ContentType": content_type})
        except Exception as exc:  # botocore raises many types
            raise StorageError(f"upload to bucket '{self.cfg.bucket}' failed: {exc}") from exc
        return key

    def url_for(self, key: str) -> str:
        if self.cfg.public_base_url:
            return f"{self.cfg.public_base_url.rstrip('/')}/{key}"
        try:
            return self._client.generate_presigned_url(
                "get_object", Params={"Bucket": self.cfg.bucket, "Key": key}, ExpiresIn=self.cfg.url_expiry)
        except Exception as exc:
            raise StorageError(f"couldn't create a link: {exc}") from exc

    def delete(self, keys: list[str]) -> None:
        keys = [k for k in keys if k]
        if not keys:
            return
        try:
            for start in range(0, len(keys), 1000):
                chunk = keys[start:start + 1000]
                result = self._client.delete_objects(
                    Bucket=self.cfg.bucket, Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True})
                errors = result.get("Errors") or []
                if errors:
                    raise StorageError(f"couldn't delete {len(errors)} file(s): {errors[0].get('Message')}")
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError(f"delete failed: {exc}") from exc

    def self_test(self, scratch_dir: Path) -> str:
        """Upload a small file, download it through its public link like Meta would, delete it."""
        scratch_dir.mkdir(parents=True, exist_ok=True)
        probe = scratch_dir / f"probe-{secrets.token_hex(4)}.txt"
        body = f"social-portal storage test {secrets.token_hex(8)}\n"
        probe.write_text(body)
        key = None
        try:
            key = self.upload(probe, "text/plain")
            url = self.url_for(key)
            try:
                response = httpx.get(url, timeout=20, follow_redirects=False)
            except httpx.HTTPError as exc:
                raise StorageError(f"uploaded, but the link couldn't be opened: {exc}") from exc
            if response.status_code != 200 or response.text != body:
                raise StorageError(
                    f"uploaded, but the link returned HTTP {response.status_code} - "
                    "check the public URL setting or the bucket's access rules")
            return url.split("?")[0]
        finally:
            probe.unlink(missing_ok=True)
            if key:
                self.delete([key])
