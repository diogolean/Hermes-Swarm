"""Zero-LLM Creative Studio: strip metadata, blur, and play-button overlays."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
PRESET_DEFAULTS = (
    {
        "id": "gam-video-bait",
        "name": "GAM Video Bait",
        "strip_metadata": True,
        "blur_radius": 12,
        "blur_mode": "full",
        "play_button": True,
        "play_size_pct": 22,
        "play_style": "glass",
        "play_opacity": 92,
        "duration_badge": "0:42",
        "output_format": "jpg",
    },
    {
        "id": "clean-blur-only",
        "name": "Clean Blur Only",
        "strip_metadata": True,
        "blur_radius": 10,
        "blur_mode": "full",
        "play_button": False,
        "output_format": "jpg",
    },
    {
        "id": "clean-metadata-only",
        "name": "Clean Metadata Only",
        "strip_metadata": True,
        "blur_radius": 0,
        "play_button": False,
        "output_format": "jpg",
    },
    {
        "id": "subtle-play-overlay",
        "name": "Subtle Play Overlay",
        "strip_metadata": True,
        "blur_radius": 4,
        "blur_mode": "edges",
        "play_button": True,
        "play_size_pct": 18,
        "play_style": "minimal_white",
        "play_opacity": 85,
        "duration_badge": "",
        "output_format": "jpg",
    },
)


class CreativeStudioError(ValueError):
    """A creative studio request cannot be completed."""


def media_root(home: Path | None = None) -> Path:
    if home is not None:
        return Path(home) / "media"
    swarm = os.environ.get("HERMES_SWARM_HOME", "").strip()
    if swarm:
        return Path(swarm) / "media"
    return Path("/srv/hermes/media")


def presets_path(home: Path | None = None) -> Path:
    if home is not None:
        return Path(home) / "swarm-bot" / "creative-presets.json"
    swarm = os.environ.get("HERMES_SWARM_HOME", "").strip()
    if swarm:
        return Path(swarm) / "swarm-bot" / "creative-presets.json"
    return Path("/srv/hermes/swarm-bot/creative-presets.json")


def processed_dir(home: Path | None = None) -> Path:
    return media_root(home) / "processed"


def resolve_media_path(home: Path | None, relative: str) -> Path:
    raw = (relative or "").strip().lstrip("/")
    path = Path(raw)
    if not raw or path.is_absolute() or ".." in path.parts:
        raise CreativeStudioError("media path is not allowed")
    root = media_root(home).resolve()
    target = (root / path).resolve()
    if root not in target.parents:
        raise CreativeStudioError("media path is not allowed")
    if not target.is_file():
        raise CreativeStudioError("media file not found")
    if target.suffix.lower() not in IMAGE_SUFFIXES:
        raise CreativeStudioError("creative studio accepts images only")
    return target


def infer_source(relative: str) -> str:
    text = relative.replace("\\", "/").casefold()
    if text.startswith("processed/") or "/processed/" in text:
        return "processed"
    if "runpod" in text:
        return "runpod-expert"
    if "civitai" in text:
        return "civitai-expert"
    return "all"


def list_library(home: Path | None = None, *, source: str = "all", limit: int = 40) -> dict[str, Any]:
    root = media_root(home)
    wanted = (source or "all").strip() or "all"
    rows: list[dict[str, Any]] = []
    if root.is_dir():
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            try:
                resolved = path.resolve()
                relative = resolved.relative_to(root.resolve()).as_posix()
            except (OSError, ValueError):
                continue
            tag = infer_source(relative)
            if wanted != "all" and tag != wanted:
                continue
            stat = resolved.stat()
            rows.append(
                {
                    "filename": resolved.name,
                    "path": relative,
                    "source": tag,
                    "size": int(stat.st_size),
                    "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "preview_url": f"/api/media/file?name={quote(relative)}",
                }
            )
    rows.sort(key=lambda row: str(row.get("mtime") or ""), reverse=True)
    return {"images": rows[: max(1, min(int(limit or 40), 200))], "source": wanted}


def default_params() -> dict[str, Any]:
    return {
        "strip_metadata": True,
        "blur_radius": 0.0,
        "blur_mode": "full",
        "play_button": False,
        "play_size_pct": 22,
        "play_style": "glass",
        "play_opacity": 90,
        "duration_badge": "",
        "output_format": "jpg",
        "quality": 92,
    }


def normalize_params(raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    params = default_params()
    data = dict(raw or {})
    params["strip_metadata"] = bool(data.get("strip_metadata", True))
    try:
        params["blur_radius"] = max(0.0, min(30.0, float(data.get("blur_radius", 0) or 0)))
    except (TypeError, ValueError):
        params["blur_radius"] = 0.0
    mode = str(data.get("blur_mode") or "full")
    params["blur_mode"] = mode if mode in {"full", "edges", "center_focus"} else "full"
    params["play_button"] = bool(data.get("play_button", False))
    try:
        params["play_size_pct"] = max(10, min(45, int(data.get("play_size_pct", 22) or 22)))
    except (TypeError, ValueError):
        params["play_size_pct"] = 22
    style = str(data.get("play_style") or "glass")
    params["play_style"] = style if style in {"glass", "minimal_white", "video_red", "dark_circle"} else "glass"
    try:
        params["play_opacity"] = max(30, min(100, int(data.get("play_opacity", 90) or 90)))
    except (TypeError, ValueError):
        params["play_opacity"] = 90
    params["duration_badge"] = str(data.get("duration_badge") or "")[:12]
    fmt = str(data.get("output_format") or "jpg").lower()
    params["output_format"] = fmt if fmt in {"jpg", "png", "webp"} else "jpg"
    params["quality"] = 92
    return params


def _require_pil():
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageFont
    except ImportError as exc:
        raise CreativeStudioError("Pillow is required for Creative Studio") from exc
    return Image, ImageDraw, ImageFilter, ImageFont


def _blur_image(image, radius: float, mode: str, ImageFilter):
    if radius <= 0:
        return image
    blurred = image.filter(ImageFilter.GaussianBlur(radius=radius))
    if mode == "full":
        return blurred
    width, height = image.size
    if mode == "edges":
        inset_x = max(1, width // 6)
        inset_y = max(1, height // 6)
        blurred.paste(image.crop((inset_x, inset_y, width - inset_x, height - inset_y)), (inset_x, inset_y))
        return blurred
    # center_focus: keep a sharp oval in the middle
    from PIL import Image, ImageDraw

    mask = Image.new("L", image.size, 0)
    draw = ImageDraw.Draw(mask)
    pad_x = width // 5
    pad_y = height // 5
    draw.ellipse((pad_x, pad_y, width - pad_x, height - pad_y), fill=255)
    return Image.composite(image, blurred, mask)


def _play_colors(style: str, opacity: int) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    alpha = int(255 * (opacity / 100.0))
    if style == "video_red":
        return (220, 32, 32, alpha), (255, 255, 255, alpha)
    if style == "minimal_white":
        return (255, 255, 255, alpha), (20, 20, 20, alpha)
    if style == "dark_circle":
        return (12, 12, 12, alpha), (255, 255, 255, alpha)
    return (255, 255, 255, int(alpha * 0.55)), (255, 255, 255, alpha)


def _draw_play(image, params: Mapping[str, Any], Image, ImageDraw, ImageFont):
    if not params.get("play_button"):
        if not str(params.get("duration_badge") or "").strip():
            return image
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    width, height = image.size
    if params.get("play_button"):
        size = int(min(width, height) * (int(params["play_size_pct"]) / 100.0))
        size = max(16, size)
        cx, cy = width // 2, height // 2
        fill, ink = _play_colors(str(params["play_style"]), int(params["play_opacity"]))
        box = (cx - size // 2, cy - size // 2, cx + size // 2, cy + size // 2)
        draw.ellipse(box, fill=fill)
        tri_w = int(size * 0.34)
        tri_h = int(size * 0.40)
        left = cx - tri_w // 3
        draw.polygon([(left, cy - tri_h // 2), (left, cy + tri_h // 2), (left + tri_w, cy)], fill=ink)
    badge = str(params.get("duration_badge") or "").strip()
    if badge:
        font = ImageFont.load_default()
        pad = 6
        text_w = max(28, 7 * len(badge) + 10)
        text_h = 16
        x1 = width - text_w - 10
        y1 = height - text_h - 10
        draw.rounded_rectangle((x1, y1, x1 + text_w, y1 + text_h), radius=8, fill=(0, 0, 0, 180))
        draw.text((x1 + pad, y1 + 2), badge, fill=(255, 255, 255, 255), font=font)
    base = image.convert("RGBA")
    return Image.alpha_composite(base, overlay)


def render_image(source: Path, params: Mapping[str, Any] | None = None):
    Image, ImageDraw, ImageFilter, ImageFont = _require_pil()
    chosen = normalize_params(params)
    with Image.open(source) as opened:
        image = opened.convert("RGBA")
        original_info = dict(opened.info)
        exif = opened.getexif()
    image = _blur_image(image, float(chosen["blur_radius"]), str(chosen["blur_mode"]), ImageFilter)
    image = _draw_play(image, chosen, Image, ImageDraw, ImageFont)
    fmt = chosen["output_format"]
    if fmt == "jpg":
        out = image.convert("RGB")
        save_fmt = "JPEG"
    elif fmt == "png":
        out = image
        save_fmt = "PNG"
    else:
        out = image
        save_fmt = "WEBP"
    buffer = io.BytesIO()
    save_kwargs: dict[str, Any] = {"format": save_fmt}
    if save_fmt in {"JPEG", "WEBP"}:
        save_kwargs["quality"] = int(chosen["quality"])
    if not chosen["strip_metadata"]:
        if exif:
            save_kwargs["exif"] = exif.tobytes()
        if original_info.get("icc_profile"):
            save_kwargs["icc_profile"] = original_info["icc_profile"]
    out.save(buffer, **save_kwargs)
    return buffer.getvalue(), chosen


def preview_image(home: Path | None, media_path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    Image, _draw, _filter, _font = _require_pil()
    source = resolve_media_path(home, media_path)
    payload, chosen = render_image(source, params)
    with Image.open(io.BytesIO(payload)) as image:
        image.thumbnail((640, 640))
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=82)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return {"ok": True, "preview": f"data:image/jpeg;base64,{encoded}", "params": chosen, "media_path": media_path}


def process_one(home: Path | None, media_path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    source = resolve_media_path(home, media_path)
    payload, chosen = render_image(source, params)
    folder = processed_dir(home)
    folder.mkdir(parents=True, exist_ok=True)
    suffix = ".jpg" if chosen["output_format"] == "jpg" else f".{chosen['output_format']}"
    name = f"{source.stem}-{int(time.time() * 1000)}-{os.urandom(2).hex()}{suffix}"
    target = folder / name
    target.write_bytes(payload)
    relative = f"processed/{name}"
    return {
        "path": relative,
        "filename": name,
        "preview_url": f"/api/media/file?name={quote(relative)}",
        "source_path": media_path,
        "params": chosen,
    }


def process_batch(
    home: Path | None,
    *,
    media_paths: list[str] | None = None,
    source: str = "",
    latest: int = 0,
    params: Mapping[str, Any] | None = None,
    preset_id: str = "",
) -> dict[str, Any]:
    chosen = dict(params or {})
    if preset_id:
        preset = get_preset(home, preset_id)
        merged = dict(preset)
        merged.update(chosen)
        chosen = merged
    paths = [str(item) for item in (media_paths or []) if str(item).strip()]
    if not paths and source:
        library = list_library(home, source=source, limit=max(1, int(latest or 5)))
        paths = [str(row["path"]) for row in library["images"][: max(1, int(latest or 5))]]
    if not paths:
        raise CreativeStudioError("no media paths selected")
    outputs = [process_one(home, path, chosen) for path in paths]
    return {"ok": True, "outputs": outputs, "count": len(outputs)}


def load_presets(home: Path | None = None) -> list[dict[str, Any]]:
    path = presets_path(home)
    if not path.is_file():
        save_presets(home, [dict(row) for row in PRESET_DEFAULTS])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    rows = raw.get("presets") if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or not rows:
        rows = [dict(row) for row in PRESET_DEFAULTS]
        save_presets(home, rows)
    return [row for row in rows if isinstance(row, dict) and row.get("id")]


def save_presets(home: Path | None, rows: list[dict[str, Any]]) -> None:
    path = presets_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"presets": rows}, indent=2) + "\n", encoding="utf-8")


def get_preset(home: Path | None, preset_id: str) -> dict[str, Any]:
    for row in load_presets(home):
        if str(row.get("id") or "") == preset_id or str(row.get("name") or "") == preset_id:
            return row
    raise CreativeStudioError("preset not found")


def upsert_preset(home: Path | None, payload: Mapping[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise CreativeStudioError("preset name is required")
    ident = str(payload.get("id") or re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-") or "preset")
    row = {"id": ident, "name": name, **normalize_params(payload)}
    rows = [item for item in load_presets(home) if str(item.get("id") or "") != ident]
    rows.append(row)
    save_presets(home, rows)
    return row


def delete_preset(home: Path | None, preset_id: str) -> dict[str, Any]:
    rows = load_presets(home)
    kept = [row for row in rows if str(row.get("id") or "") != preset_id]
    if len(kept) == len(rows):
        raise CreativeStudioError("preset not found")
    save_presets(home, kept)
    return {"ok": True, "id": preset_id}


def parse_chat_request(message: str) -> dict[str, Any] | None:
    text = (message or "").strip()
    lowered = text.casefold()
    if "creative-processor" not in lowered and "creative studio" not in lowered and "strip metadata" not in lowered:
        if not (("blur" in lowered or "play button" in lowered) and ("runpod" in lowered or "civitai" in lowered or "latest" in lowered)):
            return None
    source = "all"
    if "runpod" in lowered:
        source = "runpod-expert"
    elif "civitai" in lowered:
        source = "civitai-expert"
    elif "processed" in lowered:
        source = "processed"
    latest = 5
    match = re.search(r"latest\s+(\d+)", lowered)
    if match:
        latest = max(1, min(40, int(match.group(1))))
    params = default_params()
    blur = re.search(r"blur\s+(\d+(?:\.\d+)?)", lowered)
    if blur:
        params["blur_radius"] = float(blur.group(1))
    if "without play" in lowered or "no play" in lowered:
        params["play_button"] = False
    elif "play button" in lowered or "play overlay" in lowered:
        params["play_button"] = True
    if "strip metadata" in lowered or "clean metadata" in lowered:
        params["strip_metadata"] = True
    return {"source": source, "latest": latest, "params": params}


def maybe_chat_reply(home: Path | None, agent_id: str, message: str) -> str:
    if agent_id not in {"paid-media-expert", "runpod-expert", "civitai-expert", "media"}:
        return ""
    parsed = parse_chat_request(message)
    if parsed is None or home is None:
        return ""
    try:
        result = process_batch(home, source=str(parsed["source"]), latest=int(parsed["latest"]), params=parsed["params"])
    except CreativeStudioError as exc:
        return f"Creative Studio could not process that request: {exc}"
    lines = [f"Creative Studio processed {result['count']} image(s):"]
    for row in result["outputs"]:
        lines.append(f"- {row['path']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="HERDZ Creative Studio")
    parser.add_argument("--home", default="")
    parser.add_argument("--source", default="runpod-expert")
    parser.add_argument("--latest", type=int, default=5)
    parser.add_argument("--preset", default="")
    parser.add_argument("--blur", type=float, default=0)
    parser.add_argument("--play", action="store_true")
    args = parser.parse_args(argv)
    home = Path(args.home) if args.home else None
    params = default_params()
    params["blur_radius"] = args.blur
    params["play_button"] = bool(args.play)
    result = process_batch(home, source=args.source, latest=args.latest, params=params, preset_id=args.preset)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
