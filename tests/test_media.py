import pytest
from PIL import Image

from social_portal import media


def test_png_with_transparency_becomes_jpeg(image_file, tmp_path):
    src = image_file("logo.png", size=(1200, 1200), mode="RGBA")
    info = media.prepare_image(src, tmp_path / "out.jpg", "feed")
    assert info.content_type == "image/jpeg"
    with Image.open(info.path) as im:
        assert im.format == "JPEG" and im.mode == "RGB"
        assert im.size == (1200, 1200)


def test_large_image_is_scaled_to_1440(image_file, tmp_path):
    info = media.prepare_image(image_file(size=(4000, 5000)), tmp_path / "out.jpg", "feed")
    assert (info.width, info.height) == (1440, 1800)
    assert info.size <= media.IMAGE_MAX_BYTES


def test_feed_shapes_are_refused_never_cropped(image_file, tmp_path):
    with pytest.raises(media.MediaError, match="choose the crop with Edit"):
        media.prepare_image(image_file(size=(1080, 1920)), tmp_path / "out.jpg", "feed")
    with pytest.raises(media.MediaError, match="3.00:1"):
        media.prepare_image(image_file("wide.png", size=(3000, 1000)), tmp_path / "wide.jpg", "feed")
    edge = media.prepare_image(image_file("edge.png", size=(1080, 1350)), tmp_path / "edge.jpg", "feed")
    assert (edge.width, edge.height) == (1080, 1350)
    tiny = media.prepare_image(image_file("tiny.png", size=(200, 200)), tmp_path / "tiny.jpg", "feed")
    assert (tiny.width, tiny.height) == (320, 320) and "scaled up" in tiny.warnings[0]
    fine = media.prepare_image(image_file("ok.png", size=(1080, 1080)), tmp_path / "ok.jpg", "feed")
    assert not fine.warnings
    # stories take 9:16, with a warning for other shapes
    assert not media.prepare_image(image_file(size=(1080, 1920)), tmp_path / "s.jpg", "story").warnings
    assert media.prepare_image(image_file(size=(1080, 1080)), tmp_path / "s2.jpg", "story").warnings


def test_exif_rotation_is_applied(tmp_path):
    src = tmp_path / "rotated.jpg"
    im = Image.new("RGB", (1350, 1080), (10, 20, 30))
    exif = im.getexif()
    exif[0x0112] = 6  # rotate 90 degrees when displayed
    im.save(src, exif=exif)
    info = media.prepare_image(src, tmp_path / "out.jpg", "feed")
    assert (info.width, info.height) == (1080, 1350)


def test_reel_video_is_accepted_and_remuxed(video_file, tmp_path):
    info = media.prepare_video(video_file(), tmp_path / "out.mp4", "reel")
    assert info.media_type == "video" and info.width == 1080 and info.height == 1920
    assert 3.9 <= info.duration <= 4.1
    assert not info.warnings
    data = (tmp_path / "out.mp4").read_bytes()
    assert 0 < data.find(b"moov") < data.find(b"mdat")  # index at the start ("faststart")


def test_video_rules(video_file, tmp_path):
    with pytest.raises(media.MediaError, match="3-900"):
        media.prepare_video(video_file("short.mp4", seconds=2), tmp_path / "a.mp4", "reel")
    with pytest.raises(media.MediaError, match="MP4 or MOV"):
        media.prepare_video(video_file("vp9.webm", vcodec="libvpx-vp9", acodec="libopus", size="320x568",
                                       extra=("-deadline", "realtime")), tmp_path / "b.mp4", "reel")
    with pytest.raises(media.MediaError, match="H.264"):
        media.prepare_video(video_file("vp9.mp4", vcodec="libvpx-vp9", size="320x568",
                                       extra=("-deadline", "realtime")), tmp_path / "b2.mp4", "reel")
    with pytest.raises(media.MediaError, match="AAC"):
        media.prepare_video(video_file("mp3.mov", acodec="libmp3lame", size="320x568"), tmp_path / "b3.mp4", "reel")
    wide = media.prepare_video(video_file("wide.mp4", size="1280x720"), tmp_path / "c.mp4", "reel")
    assert any("9:16" in w for w in wide.warnings)
    silent = media.prepare_video(video_file("silent.mp4", acodec=None), tmp_path / "d.mp4", "story")
    assert silent.duration >= 3
    with pytest.raises(media.MediaError, match="3-60"):
        media.prepare_video(video_file("long.mp4", seconds=61, size="320x568"), tmp_path / "e.mp4", "carousel")


def test_sniff(image_file, video_file, tmp_path):
    assert media.sniff(image_file()) == "image"
    assert media.sniff(video_file()) == "video"
    junk = tmp_path / "notes.txt"
    junk.write_text("hello")
    assert media.sniff(junk) == ""


def test_caption_and_collaborators():
    assert media.caption_problems("hello #a #b @c") == []
    assert media.caption_problems("x" * 2201)
    assert media.caption_problems(" ".join(f"#t{i}" for i in range(31)))
    assert media.parse_collaborators("@one, two three") == ["one", "two", "three"]
    with pytest.raises(media.MediaError):
        media.parse_collaborators("a b c d")
    with pytest.raises(media.MediaError):
        media.parse_collaborators("bad-name!")


def test_composition():
    assert media.composition_problems("image", ["image"]) == []
    assert media.composition_problems("image", ["video"])
    assert media.composition_problems("carousel", ["image"])
    assert media.composition_problems("carousel", ["image", "video"]) == []
    assert media.composition_problems("carousel", ["image"] * 11)
    assert media.composition_problems("reel", ["video"]) == []
    assert media.composition_problems("reel", ["video"], has_cover=True) == []
    assert media.composition_problems("image", ["image"], has_cover=True)
    assert media.composition_problems("story", ["video"]) == []
