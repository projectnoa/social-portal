"""Checks and light preparation of uploaded media so Instagram accepts it.

Images are converted to sRGB JPEG (Instagram's API only takes JPEG), turned upright, scaled
down to 1440 px wide and kept under 8 MB. The portal never crops: feed photos outside
Instagram's shapes (4:5 to 1.91:1) are refused, and the new-post page makes you choose the
crop in its editor before uploading. Tiny images are scaled up to Instagram's minimum width.
Videos are never re-encoded - they are checked (codec, length, size) and remuxed so the index
sits at the start of the file ("faststart").
"""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

KINDS = ("image", "carousel", "reel", "story")
KIND_LABELS = {"image": "Photo", "carousel": "Carousel", "reel": "Reel", "story": "Story"}

IMAGE_MAX_BYTES = 8 * 1024 * 1024
IMAGE_MAX_WIDTH = 1440
IMAGE_MIN_WIDTH = 320
FEED_RATIO_MIN = 4 / 5     # 0.8  (portrait 4:5)
FEED_RATIO_MAX = 1.91      # landscape 1.91:1
RATIO_TOLERANCE = 0.01
CAROUSEL_MIN, CAROUSEL_MAX = 2, 10
CAPTION_MAX = 2200
HASHTAGS_MAX = 30
MENTIONS_MAX = 20
COLLABORATORS_MAX = 3

# purpose -> (min seconds, max seconds, max bytes, soft max bytes)
VIDEO_LIMITS = {
    "reel": (3, 15 * 60, 300 * 1024 * 1024, 100 * 1024 * 1024),
    "carousel": (3, 60, 300 * 1024 * 1024, 100 * 1024 * 1024),
    "story": (3, 60, 100 * 1024 * 1024, 100 * 1024 * 1024),
}
VIDEO_CODECS = {"h264", "hevc"}
AUDIO_CODECS = {"aac"}

_heif_registered = False


class MediaError(ValueError):
    pass


@dataclass
class MediaInfo:
    media_type: str            # image | video
    path: Path
    content_type: str
    width: int
    height: int
    size: int
    duration: float | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def ratio(self) -> float:
        return self.width / self.height if self.height else 0.0


def _register_heif() -> None:
    global _heif_registered
    if _heif_registered:
        return
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()  # iPhone photos (.heic)
    except ImportError:
        pass
    _heif_registered = True


def ratio_label(width: int, height: int) -> str:
    if not height:
        return "?"
    r = width / height
    for label, value in (("9:16", 9 / 16), ("4:5", 0.8), ("1:1", 1.0), ("4:3", 4 / 3), ("16:9", 16 / 9),
                         ("1.91:1", 1.91), ("3:4", 0.75)):
        if abs(r - value) < 0.012:
            return label
    return f"{r:.2f}:1"


def sniff(path: Path) -> str:
    """'image', 'video' or '' from the file contents."""
    _register_heif()
    from PIL import Image

    try:
        with Image.open(path) as im:
            im.verify()
        return "image"
    except Exception:
        pass
    try:
        info = probe(path)
    except MediaError:
        return ""
    streams = info.get("streams") or []
    if any(s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
           for s in streams):
        return "video"
    return ""


def _to_srgb(im):
    from PIL import Image, ImageCms

    icc = im.info.get("icc_profile")
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        background = Image.new("RGBA", im.size, (255, 255, 255, 255))
        im = Image.alpha_composite(background, im)
    if icc and im.mode in ("RGB", "RGBA", "CMYK"):
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            return ImageCms.profileToProfile(im, source, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except Exception:
            pass
    return im.convert("RGB")


def prepare_image(src: Path, dst: Path, purpose: str) -> MediaInfo:
    """purpose: feed (photo/carousel), story or cover."""
    _register_heif()
    from PIL import Image, ImageOps

    warnings: list[str] = []
    try:
        im = Image.open(src)
        im.load()
    except Exception as exc:
        raise MediaError("this file isn't an image Pillow can read (JPEG, PNG, HEIC, WebP...)") from exc
    if getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1:
        warnings.append("animated image: only the first frame is posted")
    im = ImageOps.exif_transpose(im)
    im = _to_srgb(im)
    width, height = im.size
    ratio = width / height
    if purpose == "feed" and not (FEED_RATIO_MIN - RATIO_TOLERANCE <= ratio <= FEED_RATIO_MAX + RATIO_TOLERANCE):
        raise MediaError(
            f"the image is {ratio_label(width, height)} ({width}x{height}); Instagram only takes feed photos "
            "between 4:5 (portrait) and 1.91:1 (landscape) - choose the crop with Edit on the new-post page")
    if width < IMAGE_MIN_WIDTH:
        new_height = max(1, round(height * IMAGE_MIN_WIDTH / width))
        im = im.resize((IMAGE_MIN_WIDTH, new_height), Image.Resampling.LANCZOS)
        warnings.append(f"only {width} px wide, scaled up to {IMAGE_MIN_WIDTH} px (Instagram's minimum) - "
                        "it will look soft")
        width, height = im.size
    if purpose in ("story", "cover") and abs(ratio - 9 / 16) > 0.02:
        warnings.append(f"{ratio_label(width, height)} image: Instagram crops {purpose} images to 9:16")
    if width > IMAGE_MAX_WIDTH:
        height = round(height * IMAGE_MAX_WIDTH / width)
        width = IMAGE_MAX_WIDTH
        im = im.resize((width, height), Image.Resampling.LANCZOS)

    dst.parent.mkdir(parents=True, exist_ok=True)
    for quality in (92, 86, 80, 72, 64):
        im.save(dst, "JPEG", quality=quality)
        if dst.stat().st_size <= IMAGE_MAX_BYTES:
            break
    else:
        raise MediaError("couldn't get the image under 8 MB - export a smaller version")
    return MediaInfo("image", dst, "image/jpeg", width, height, dst.stat().st_size, warnings=warnings)


EDITABLE_MAX_SIDE = 2560


def editable_copy(data: bytes, max_side: int = EDITABLE_MAX_SIDE) -> bytes:
    """A JPEG the browser's editor can open (for HEIC photos, which most browsers can't show):
    upright, sRGB, at most max_side px. Only used for editing - nothing is stored."""
    _register_heif()
    from PIL import Image, ImageOps

    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as exc:
        raise MediaError("this file isn't an image the portal can read (JPEG, PNG, HEIC, WebP...)") from exc
    im = _to_srgb(ImageOps.exif_transpose(im))
    im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue()


def probe(path: Path) -> dict:
    if not shutil.which("ffprobe"):
        raise MediaError("ffprobe is missing (apt install ffmpeg)")
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=120, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("ffprobe took too long to read the video") from exc
    if result.returncode != 0:
        raise MediaError("this file isn't a video ffprobe can read")
    return json.loads(result.stdout or "{}")


def _rotation(stream: dict) -> int:
    for item in stream.get("side_data_list") or []:
        if "rotation" in item:
            try:
                return abs(int(float(item["rotation"]))) % 360
            except (TypeError, ValueError):
                pass
    try:
        return abs(int((stream.get("tags") or {}).get("rotate", 0))) % 360
    except (TypeError, ValueError):
        return 0


def _fps(stream: dict) -> float:
    raw = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "0/1"
    try:
        num, den = raw.split("/")
        return float(num) / float(den) if float(den) else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def prepare_video(src: Path, dst: Path, purpose: str) -> MediaInfo:
    """purpose: reel, carousel or story."""
    info = probe(src)
    streams = info.get("streams") or []
    videos = [s for s in streams
              if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    if not videos:
        raise MediaError("the file has no video track")
    video = videos[0]
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = (info.get("format") or {})
    container = fmt.get("format_name") or ""
    if "mp4" not in container and "mov" not in container:
        raise MediaError(f"'{container or 'unknown'}' files aren't accepted - export an MP4 or MOV")
    codec = video.get("codec_name") or "?"
    if codec not in VIDEO_CODECS:
        raise MediaError(f"the video is {codec}; Instagram needs H.264 or HEVC - re-export it as H.264 MP4")
    if audio and (audio.get("codec_name") or "?") not in AUDIO_CODECS:
        raise MediaError(f"the audio is {audio.get('codec_name')}; Instagram needs AAC - re-export with AAC audio")
    try:
        duration = float(fmt.get("duration") or video.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    if _rotation(video) in (90, 270):
        width, height = height, width
    low, high, max_bytes, soft_bytes = VIDEO_LIMITS[purpose]
    if duration < low or duration > high:
        raise MediaError(f"the video is {duration:.1f} s long; {purpose} videos must be {low}-{high} s")
    size = src.stat().st_size
    if size > max_bytes:
        raise MediaError(f"the video is {size / 1048576:.0f} MB; the limit is {max_bytes // 1048576} MB")

    warnings: list[str] = []
    if size > soft_bytes:
        warnings.append(f"{size / 1048576:.0f} MB is large - if Instagram rejects it, export a smaller file")
    ratio = width / height if height else 0
    if purpose in ("reel", "story") and abs(ratio - 9 / 16) > 0.02:
        warnings.append(f"{ratio_label(width, height)} video: {purpose}s look best at 9:16 (1080x1920)")
    if purpose in ("reel", "story") and height and height < 960:
        warnings.append(f"{width}x{height} is low resolution; 1080x1920 is recommended")
    if purpose == "carousel" and ratio and not (FEED_RATIO_MIN - RATIO_TOLERANCE <= ratio
                                                <= FEED_RATIO_MAX + RATIO_TOLERANCE):
        warnings.append(f"{ratio_label(width, height)} video: Instagram crops carousel items to the first item's shape")
    fps = _fps(video)
    if fps and not 23 <= fps <= 60.5:
        warnings.append(f"{fps:.0f} fps: Instagram expects 23-60 fps")

    dst.parent.mkdir(parents=True, exist_ok=True)
    if not shutil.which("ffmpeg"):
        raise MediaError("ffmpeg is missing (apt install ffmpeg)")
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
           "-c", "copy", "-movflags", "+faststart", str(dst)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("preparing the video took too long") from exc
    if result.returncode != 0:
        raise MediaError(f"ffmpeg couldn't prepare the video: {result.stderr.strip()[:300]}")
    return MediaInfo("video", dst, "video/mp4", width, height, dst.stat().st_size,
                     duration=round(duration, 2), warnings=warnings)


# --- post-level checks ------------------------------------------------------------------
HASHTAG_RE = re.compile(r"(?<![\w&])#\w+")
MENTION_RE = re.compile(r"(?<![\w.])@[A-Za-z0-9._]+")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")


def caption_problems(caption: str) -> list[str]:
    problems = []
    if len(caption) > CAPTION_MAX:
        problems.append(f"the caption is {len(caption)} characters; the limit is {CAPTION_MAX}")
    tags = len(HASHTAG_RE.findall(caption))
    if tags > HASHTAGS_MAX:
        problems.append(f"{tags} hashtags; Instagram allows {HASHTAGS_MAX}")
    mentions = len(MENTION_RE.findall(caption))
    if mentions > MENTIONS_MAX:
        problems.append(f"{mentions} @mentions; Instagram allows {MENTIONS_MAX}")
    return problems


def parse_collaborators(raw: str) -> list[str]:
    names = [n.strip().lstrip("@") for n in re.split(r"[\s,;]+", raw or "") if n.strip().lstrip("@")]
    bad = [n for n in names if not USERNAME_RE.match(n)]
    if bad:
        raise MediaError(f"not a valid Instagram username: {', '.join(bad)}")
    if len(names) > COLLABORATORS_MAX:
        raise MediaError(f"up to {COLLABORATORS_MAX} collaborators")
    return names


def composition_problems(kind: str, items: list[str], has_cover: bool = False) -> list[str]:
    """items: media types in order ('image' / 'video')."""
    n = len(items)
    if kind == "image":
        if n != 1 or items[0] != "image":
            return ["a photo post needs exactly one image"]
    elif kind == "carousel":
        if not CAROUSEL_MIN <= n <= CAROUSEL_MAX:
            return [f"a carousel needs {CAROUSEL_MIN}-{CAROUSEL_MAX} images or videos (you added {n})"]
    elif kind == "reel":
        if n != 1 or items[0] != "video":
            return ["a reel needs exactly one video"]
    elif kind == "story":
        if n != 1:
            return ["a story needs exactly one image or video"]
    else:
        return [f"unknown post type '{kind}'"]
    if has_cover and kind != "reel":
        return ["a cover image only applies to reels"]
    return []


def image_purpose(kind: str) -> str:
    return "story" if kind == "story" else "feed"


def video_purpose(kind: str) -> str:
    return {"carousel": "carousel", "story": "story"}.get(kind, "reel")
