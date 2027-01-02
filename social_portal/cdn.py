"""Downloading pictures and videos from Instagram's CDN.

The links the API returns for shared posts, story mentions and photos in DMs (and for post
pictures) expire after a while, so the portal keeps its own copy. Only https links on Meta's
media hosts are fetched, redirects included, and every download has a size limit.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import __version__

log = logging.getLogger("social_portal")

ALLOWED_HOSTS = ("fbsbx.com", "fbcdn.net", "cdninstagram.com", "instagram.com", "facebook.com")
MAX_REDIRECTS = 5
THUMB_SIZE = 640

EXTENSIONS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
    "image/heic": ".heic", "image/heif": ".heic",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/ogg": ".ogg", "audio/wav": ".wav",
}


class FetchError(Exception):
    """A download failed. `permanent` means trying again won't help (wrong type, too big...)."""

    def __init__(self, message: str, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


def allowed(url: str | None) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10), follow_redirects=False, transport=transport,
                             headers={"User-Agent": f"social-portal/{__version__}"})


def _sniff(head: bytes) -> str:
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head[:4] == b"GIF8":
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return "image/heic"
        if brand.startswith(b"M4A"):
            return "audio/mp4"
        return "video/quicktime" if brand == b"qt  " else "video/mp4"
    if head[:3] == b"ID3" or head[:2] == b"\xff\xfb":
        return "audio/mpeg"
    if head[:4] == b"OggS":
        return "audio/ogg"
    return ""


async def download(http: httpx.AsyncClient, url: str, dest_base: Path, max_bytes: int) -> tuple[Path, str]:
    """Save a picture, video or audio file as dest_base + extension. Returns (path, content type)."""
    for _hop in range(MAX_REDIRECTS + 1):
        if not allowed(url):
            raise FetchError("the link doesn't point to Instagram's media servers", permanent=True)
        try:
            async with http.stream("GET", url) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise FetchError("redirect without a target")
                    url = str(response.url.join(location))
                    continue
                if response.status_code in (403, 404, 410):
                    raise FetchError(f"HTTP {response.status_code} - the link has probably expired", permanent=True)
                if response.status_code != 200:
                    raise FetchError(f"HTTP {response.status_code}")
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise FetchError(f"{int(declared) // 1048576} MB is more than the portal keeps", permanent=True)
                ctype = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                tmp = dest_base.with_name(dest_base.name + ".part")
                size = 0
                head = b""
                try:
                    with tmp.open("wb") as out:
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > max_bytes:
                                raise FetchError(f"more than {max_bytes // 1048576} MB - not kept", permanent=True)
                            if len(head) < 32:
                                head += chunk[: 32 - len(head)]
                            out.write(chunk)
                    if ctype not in EXTENSIONS:
                        ctype = _sniff(head) or ctype
                    if ctype not in EXTENSIONS:
                        raise FetchError(f"not a picture, video or audio file ({ctype or 'unknown type'})",
                                         permanent=True)
                    if size == 0:
                        raise FetchError("empty file")
                    path = dest_base.with_name(dest_base.name + EXTENSIONS[ctype])
                    tmp.replace(path)
                    return path, ctype
                finally:
                    tmp.unlink(missing_ok=True)
        except httpx.HTTPError as exc:
            raise FetchError(f"network error: {exc}") from exc
    raise FetchError("too many redirects", permanent=True)


def make_thumb(src: Path, dest: Path, size: int = THUMB_SIZE) -> bool:
    """A small JPEG of a picture, or of a video's first second. False if it couldn't be made."""
    try:
        if src.suffix.lower() in (".mp4", ".mov", ".webm"):
            if not shutil.which("ffmpeg"):
                return False
            result = subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", "0.5", "-i", str(src),
                                     "-frames:v", "1", "-vf", f"scale='min({size},iw)':-2", str(dest)],
                                    capture_output=True, timeout=60, check=False)
            if result.returncode != 0 or not dest.exists():  # very short clip: take the first frame
                subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(src), "-frames:v", "1",
                                "-vf", f"scale='min({size},iw)':-2", str(dest)],
                               capture_output=True, timeout=60, check=False)
            return dest.exists() and dest.stat().st_size > 0
        from PIL import Image, ImageOps

        from .media import _register_heif

        _register_heif()
        with Image.open(src) as im:
            im.seek(0)
            frame = ImageOps.exif_transpose(im)
            if frame.mode in ("RGBA", "LA", "P"):
                frame = frame.convert("RGBA")
                background = Image.new("RGBA", frame.size, (255, 255, 255, 255))
                frame = Image.alpha_composite(background, frame)
            frame = frame.convert("RGB")
            frame.thumbnail((size, size))
            frame.save(dest, "JPEG", quality=82)
        return True
    except Exception as exc:  # noqa: BLE001 - a missing preview is not worth failing over
        log.warning("couldn't make a preview of %s: %s", src.name, exc)
        dest.unlink(missing_ok=True)
        return False
