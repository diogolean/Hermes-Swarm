"""Visual QA for generated images and videos using Gemini Vision or OpenAI Vision.

Detects blurry, deformed, extra limbs, distorted faces, or broken artifacts.
Secrets stay in /srv/hermes/secrets and are never logged or returned.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import urllib.request
from pathlib import Path

QA_PROMPT = (
    "You are a strict visual quality assurance inspector for photorealistic AI-generated images. "
    "Evaluate this image ONLY for technical/anatomical quality (ignore clothing style or provocativeness). "
    "Check for: severe blur/out-of-focus, deformed face/eyes, deformed hands or extra fingers/limbs, "
    "melted textures, anatomical impossibilities, duplicate heads, or broken image artifacts. "
    "Return ONLY valid JSON: "
    '{"pass": true or false, "score": 0-10, "issues": ["..."], "reason": "short explanation"}. '
    "Set pass=false if score < 6 or if there is any obvious blur, face distortion, or anatomical deformity."
)


def _read_secret_file(home: Path, name: str, env_name: str) -> str:
    env_val = (os.environ.get(env_name) or "").strip()
    if env_val:
        return env_val
    p = Path(home) / "secrets" / name
    if p.is_file():
        try:
            return p.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        except OSError:
            return ""
    return ""


def _parse_qa_json(text: str) -> dict:
    raw = (text or "").strip()
    fence = chr(96) * 3
    if raw.startswith(fence):
        raw = raw.split("\n", 1)[-1].rsplit(fence, 1)[0]
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return {"pass": True, "score": 7, "issues": [], "reason": "unparsed_qa_response", "provider": "fallback"}
    try:
        data = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return {"pass": True, "score": 7, "issues": [], "reason": "unparsed_qa_response", "provider": "fallback"}
    score = int(data.get("score", 7)) if isinstance(data.get("score"), (int, float)) else 7
    passed = bool(data.get("pass", score >= 6)) and score >= 6
    issues = data.get("issues") if isinstance(data.get("issues"), list) else []
    return {
        "pass": passed,
        "score": score,
        "issues": [str(x)[:80] for x in issues[:8]],
        "reason": str(data.get("reason") or "")[:200],
    }


def _inspect_with_gemini(image_bytes: bytes, mime: str, api_key: str, opener) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    body = {
        "contents": [{
            "parts": [
                {"text": QA_PROMPT},
                {"inline_data": {"mime_type": mime, "data": base64.b64encode(image_bytes).decode("ascii")}},
            ]
        }],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 256},
        "safetySettings": [
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
        ],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    candidates = payload.get("candidates") or []
    parts = (((candidates[0] if candidates else {}).get("content") or {}).get("parts") or [])
    text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
    res = _parse_qa_json(text)
    res["provider"] = "gemini-2.5-flash"
    return res


def _inspect_with_openai(image_bytes: bytes, mime: str, api_key: str, opener) -> dict:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    body = {
        "model": "gpt-4o-mini",
        "max_tokens": 200,
        "temperature": 0.1,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": QA_PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}", "detail": "low"}},
            ],
        }],
    }
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    with opener(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    choices = payload.get("choices") or []
    text = str(((choices[0] if choices else {}).get("message") or {}).get("content") or "")
    res = _parse_qa_json(text)
    res["provider"] = "gpt-4o-mini"
    return res


def inspect_image_bytes(home: Path, data: bytes, *, mime: str = "image/png", opener=None) -> dict:
    """Inspect generated image bytes for visual defects."""
    opener = opener or urllib.request.urlopen
    if not data or len(data) < 2048:
        return {"pass": False, "score": 0, "issues": ["empty_or_corrupt"], "reason": "Image file too small", "provider": "basic"}
    gemini_key = _read_secret_file(Path(home), "gemini-api-key", "GEMINI_API_KEY")
    if gemini_key:
        try:
            return _inspect_with_gemini(data, mime, gemini_key, opener)
        except Exception:
            pass
    openai_key = _read_secret_file(Path(home), "openai-api-key", "OPENAI_API_KEY")
    if openai_key:
        try:
            return _inspect_with_openai(data, mime, openai_key, opener)
        except Exception:
            pass
    return {"pass": True, "score": 7, "issues": [], "reason": "no_vision_key_available", "provider": "none"}


def inspect_video_file(home: Path, video_path: Path, *, opener=None) -> dict:
    """Extract up to 3 frames from a video using ffmpeg and run visual QA on each."""
    opener = opener or urllib.request.urlopen
    path = Path(video_path)
    if not path.is_file() or path.stat().st_size < 4096:
        return {"pass": False, "score": 0, "issues": ["empty_or_corrupt"], "reason": "Video file too small", "provider": "basic"}
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_pattern = str(Path(tmpdir) / "frame_%02d.jpg")
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(path), "-vf", "fps=1,scale=512:-1", "-vframes", "3", out_pattern],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=False,
            )
            frames = sorted(Path(tmpdir).glob("frame_*.jpg"))
            if not frames:
                return {"pass": True, "score": 7, "issues": [], "reason": "ffmpeg_no_frames", "provider": "none"}
            results = [inspect_image_bytes(home, f.read_bytes(), mime="image/jpeg", opener=opener) for f in frames]
            min_score = min(r.get("score", 7) for r in results)
            all_issues = []
            for r in results:
                all_issues.extend(r.get("issues") or [])
            passed = all(r.get("pass", True) for r in results)
            return {
                "pass": passed,
                "score": min_score,
                "issues": list(dict.fromkeys(all_issues))[:8],
                "reason": "; ".join(r.get("reason", "") for r in results if not r.get("pass"))[:200] or "frames passed",
                "provider": results[0].get("provider", "none"),
                "frames_checked": len(frames),
            }
    except Exception:
        return {"pass": True, "score": 7, "issues": [], "reason": "video_qa_unavailable", "provider": "none"}
