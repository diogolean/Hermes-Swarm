"""Creative Studio: metadata strip, blur, play overlay, path safety, batches."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from hermes_swarm.creative_studio import (
    CreativeStudioError,
    list_library,
    load_presets,
    preview_image,
    process_batch,
    process_one,
    resolve_media_path,
)


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes"
    (home / "media" / "runpod").mkdir(parents=True)
    (home / "swarm-bot").mkdir(parents=True)
    return home


def _jpeg_with_exif(path: Path) -> None:
    image = Image.new("RGB", (80, 60), (40, 80, 120))
    exif = image.getexif()
    exif[271] = "HERDZ-CAM"
    image.save(path, format="JPEG", exif=exif, quality=90)


def _png_with_text(path: Path) -> None:
    image = Image.new("RGB", (64, 64), (200, 30, 30))
    info = PngInfo()
    info.add_text("Comment", "generator-secret")
    image.save(path, format="PNG", pnginfo=info)


def test_strip_metadata_clears_exif_and_png_text(tmp_path: Path):
    home = _home(tmp_path)
    jpeg = home / "media" / "runpod" / "shot.jpg"
    png = home / "media" / "runpod" / "card.png"
    _jpeg_with_exif(jpeg)
    _png_with_text(png)
    process_one(home, "runpod/shot.jpg", {"strip_metadata": True, "blur_radius": 0, "play_button": False, "output_format": "jpg"})
    process_one(home, "runpod/card.png", {"strip_metadata": True, "blur_radius": 0, "play_button": False, "output_format": "png"})
    out_jpg = next((home / "media" / "processed").glob("shot-*.jpg"))
    out_png = next((home / "media" / "processed").glob("card-*.png"))
    with Image.open(out_jpg) as image:
        assert dict(image.getexif()) == {}
    with Image.open(out_png) as image:
        assert "Comment" not in image.info
        assert image.info.get("Comment") in {None, ""}


def test_blur_and_play_button_and_toggles(tmp_path: Path):
    home = _home(tmp_path)
    source = home / "media" / "runpod" / "hero.png"
    Image.new("RGB", (120, 90), (10, 10, 10)).save(source)
    blurred = process_one(home, "runpod/hero.png", {"strip_metadata": True, "blur_radius": 12, "play_button": False})
    play = process_one(
        home,
        "runpod/hero.png",
        {"strip_metadata": True, "blur_radius": 0, "play_button": True, "play_style": "glass", "duration_badge": "0:42"},
    )
    clean = process_one(home, "runpod/hero.png", {"strip_metadata": True, "blur_radius": 0, "play_button": False})
    assert (home / "media" / blurred["path"]).is_file()
    assert (home / "media" / play["path"]).is_file()
    assert (home / "media" / clean["path"]).is_file()
    assert source.is_file()
    with Image.open(home / "media" / play["path"]) as image:
        extrema = image.convert("RGB").getextrema()
        assert extrema != ((10, 10), (10, 10), (10, 10))


def test_path_traversal_is_blocked(tmp_path: Path):
    home = _home(tmp_path)
    Image.new("RGB", (16, 16), (1, 2, 3)).save(home / "media" / "runpod" / "ok.png")
    resolve_media_path(home, "runpod/ok.png")
    with pytest.raises(CreativeStudioError):
        resolve_media_path(home, "../secrets/vault.env")
    with pytest.raises(CreativeStudioError):
        resolve_media_path(home, "/etc/passwd")


def test_library_preview_batch_and_presets(tmp_path: Path):
    home = _home(tmp_path)
    Image.new("RGB", (40, 40), (9, 9, 9)).save(home / "media" / "runpod" / "a.png")
    Image.new("RGB", (40, 40), (8, 8, 8)).save(home / "media" / "runpod" / "b.png")
    library = list_library(home, source="runpod-expert", limit=10)
    assert len(library["images"]) == 2
    preview = preview_image(home, "runpod/a.png", {"blur_radius": 4, "play_button": True})
    assert preview["preview"].startswith("data:image/jpeg;base64,")
    batch = process_batch(home, media_paths=["runpod/a.png", "runpod/b.png"], params={"blur_radius": 2, "play_button": False})
    assert batch["count"] == 2
    presets = load_presets(home)
    names = {row["name"] for row in presets}
    assert "GAM Video Bait" in names
    assert "Clean Blur Only" in names
    assert "Clean Metadata Only" in names
    assert "Subtle Play Overlay" in names
