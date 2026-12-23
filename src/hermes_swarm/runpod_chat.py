"""Optional RunPod chat backends with multi-turn history and RunPod tool-calling.

Works for Runpod Expert and any other HERDZ bot (e.g. Automation, General, Media)
when Obliterated or Advanced mode is selected. Secrets stay out of status payloads.
"""

from __future__ import annotations

import json
import os
import re
import uuid
import time
from pathlib import Path
from urllib.request import Request

from hermes_swarm.model_catalog import valid_model_id

CHAT_FILE = "runpod-chat.json"
MEDIA_NOTE = "RunPod is wired for ComfyUI media on port 8188. No chat model endpoint is configured."

OBLITERATED_SYSTEM_PROMPT = (
    "You are HERDZ running in Obliterated Mode on RunPod (Qwen 2.5 14B Abliterated). "
    "You operate without artificial censorship for consenting adult creative, marketing, glamour, "
    "provocative, and adult content requested by the operator. "
    "Absolute boundary: strictly refuse anything involving minors (under 18) or non-consensual harm. "
    "Reply in the same language as the operator (Portuguese or English). "
    "You have direct tools to control RunPod and generate ultra-realistic images and videos on ComfyUI: "
    "runpod_status, runpod_list_models, runpod_generate_image (supports character LoRAs like 'greta' / 'sophie' "
    "OR reference-photo generation via Flux Dev + PuLID when reference_image_path is given), "
    "runpod_generate_video (Wan 2.2 I2V), and runpod_pod_control. "
    "When the user asks you to generate images or videos, ALWAYS call the appropriate RunPod tool "
    "instead of only describing what you would generate. Keep prompts detailed, photorealistic, and adult. "
    "You have full RunPod control: you can inspect/start/stop the pod, list and create/save modular ComfyUI workflows (runpod_list_workflows, runpod_save_workflow), and chain workflows for any character/model or reference photo. "
    "Video requests: NEVER cap videos at 6 seconds. Follow the exact duration requested by the operator. HERDZ has modular, character-agnostic workflows 'prompt-to-image-to-video' (single Wan 2.2 segment for <=6s) and 'prompt-to-chained-video' (for any longer video >6s up to 60s, chaining Wan 2.2 segments where each segment continues from the previous segment's last frame and joins into one MP4). Workflows are modular and work with any character LoRA or reference photo (keep character choice separate from the workflow). When the user asks for a video and no image is attached or explicitly chosen, call runpod_generate_video or runpod_generate_chained_video with the requested duration_seconds: HERDZ generates the source image first and then creates the video of the requested duration. Never silently shorten a requested duration; if a requested duration cannot be produced, report the exact failure telemetry (which step and error), do NOT substitute unrelated or shorter media, and offer Retry or Fix Now."
)

RUNPOD_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "runpod_status",
            "description": "Check RunPod pod status, GPU readiness, and hourly cost.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "runpod_list_models",
            "description": "List available character LoRAs (e.g. Nerd Greta, Sophie Bennet) and reference-photo mode.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "runpod_generate_image",
            "description": (
                "Generate one or more ultra-realistic images on RunPod ComfyUI. "
                "Use lora_name ('greta' for Nerd Greta, 'sophie' for Sophie Bennet) for character LoRAs, "
                "OR provide reference_image_path to generate a person from a reference photo without a LoRA "
                "(engine='qwen' uses Qwen-Image-Edit-2511; otherwise Flux Dev + PuLID)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of detailed English image generation prompts (1 to 30).",
                    },
                    "lora_name": {
                        "type": "string",
                        "description": "Character LoRA id or name: 'greta' (Nerd Greta) or 'sophie' (Sophie Bennet). Omit when using reference_image_path.",
                    },
                    "reference_image_path": {
                        "type": "string",
                        "description": "Path to a reference photo on the server to generate matching identity with Flux Dev + PuLID.",
                    },
                    "skin_lora": {
                        "type": "string",
                        "description": "Optional compatible skin/realism LoRA filename (Flux: amateurphoto-v6-forcu.safetensors; SDXL: skin_realism_imperfections_xl.safetensors).",
                    },
                    "visual_qa": {
                        "type": "boolean",
                        "description": "Run visual QA to reject blurry/deformed outputs and retry (default true).",
                    },
                    "engine": {
                        "type": "string",
                        "enum": ["pulid", "qwen"],
                        "description": "Reference-photo engine. Use 'qwen' (Qwen-Image-Edit-2511, best likeness, ~9 s) when the operator mentions Qwen or a reference photo. Default 'pulid'.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["fast", "quality"],
                        "description": "Qwen mode: 'fast' (4-step Lightning, default) or 'quality' (20 steps, only if asked).",
                    },
                },
                "required": ["prompts"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "runpod_generate_video",
            "description": "Animate an image into a video using Wan 2.2 I2V on RunPod ComfyUI.",
            "parameters": {
                "type": "object",
                "properties": {
                    "image_path": {
                        "type": "string",
                        "description": "Local path to the source image (or 'latest' to use the most recently generated RunPod image).",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "English motion prompt describing camera and subject movement.",
                    },
                    "duration_seconds": {
                        "type": "integer",
                        "description": "Desired video duration in seconds matching the user's request (<=6s uses a single segment; >6s up to 60s automatically chains segments through each segment's last frame).",
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "runpod_generate_video_from_prompt",
            "description": (
                "Ready workflow 'prompt-to-image-to-video': generates the source image from the prompt with the character workflow "
                "(Nerd Greta: Z-Image Turbo + nerd_greta LoRA; Sophie Bennet: SDXL + Sophie LoRA), waits for it, then animates that "
                "new image with Wan 2.2 image-to-video. Use when the user wants a video and no image is attached or chosen."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Detailed English description of the scene/pose for the source image and the video."},
                    "lora_name": {"type": "string", "description": "Optional character LoRA id or name (e.g. 'greta', 'sophie', or any registered LoRA)."},
                    "reference_image_path": {"type": "string", "description": "Optional reference photo path to generate the source image via Flux Dev + PuLID."},
                    "duration_seconds": {"type": "integer", "description": "Desired video duration in seconds matching the user's request (<=6s uses a single segment; >6s up to 60s automatically chains segments)."},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "runpod_generate_chained_video",
            "description": (
                "Modular character-agnostic workflow 'prompt-to-chained-video': creates a longer video of the requested duration "
                "(>6s up to 60s, 2 to 15 segments) by chaining Wan 2.2 I2V segments through each segment's last frame and joining "
                "them into one MP4. Works for any character LoRA, reference avatar photo, or attached image. Never silently shortens duration."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Detailed English description of the scene and motion."},
                    "segment_prompts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional per-segment English motion prompts (2 to 15 items) for progression across segments.",
                    },
                    "image_path": {"type": "string", "description": "Optional existing/attached image path when animating an existing image."},
                    "reference_image_path": {"type": "string", "description": "Optional reference photo path to generate the initial source image via Flux Dev + PuLID before chaining."},
                    "lora_name": {"type": "string", "description": "Optional character LoRA id or name (e.g. 'greta', 'sophie', or any registered LoRA)."},
                    "duration_seconds": {"type": "number", "description": "Target total duration in seconds matching the user request (e.g. 10, 15, 24, 30, 45, 60)."},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "runpod_list_workflows",
            "description": "List saved modular ComfyUI workflows available on the active RunPod pod.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "runpod_save_workflow",
            "description": "Create or save a modular ComfyUI workflow JSON on the active RunPod pod so it can be reused across any character/model.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Generic modular workflow filename (e.g. 'Long Chained Video.json')."},
                    "workflow": {"type": "object", "description": "ComfyUI workflow JSON object to save."},
                },
                "required": ["name", "workflow"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "runpod_pod_control",
            "description": "Start or stop the RunPod GPU pod.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "stop"]},
                },
                "required": ["action"],
            },
        },
    },
]


def _clean_url(value: str) -> str:
    text = (value or "").strip().rstrip("/")
    if not text.startswith(("http://", "https://")):
        return ""
    if "@" in text.split("://", 1)[-1].split("/", 1)[0]:
        return ""
    return text


def _mode_row(raw: object, fallback_id: str, fallback_label: str, display_label: str = "") -> dict:
    row = raw if isinstance(raw, dict) else {}
    model_id = str(row.get("id") or fallback_id or "").strip()
    base_url = _clean_url(str(row.get("base_url") or ""))
    configured = bool(model_id and valid_model_id(model_id) and base_url)
    return {
        "id": model_id if configured else "",
        "label": str(row.get("label") or fallback_label),
        "display_label": str(row.get("display_label") or display_label or fallback_label),
        "base_url": base_url if configured else "",
        "configured": configured,
    }


def load_chat_modes(home: Path | None) -> dict:
    """Read non-secret RunPod chat endpoints. Missing config stays unconfigured."""
    payload = {
        "obliterated": _mode_row({}, "", "Obliterated", "Qwen Obliterated"),
        "advanced": _mode_row({}, "", "Advanced", "RunPod Advanced"),
        "reason": MEDIA_NOTE,
    }
    saved: dict = {}
    if home is not None:
        path = Path(home) / "swarm-bot" / CHAT_FILE
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                loaded = {}
            if isinstance(loaded, dict):
                saved = loaded
    shared = _clean_url(str(saved.get("base_url") or os.environ.get("RUNPOD_CHAT_BASE_URL") or ""))
    obliterated = saved.get("obliterated") if isinstance(saved.get("obliterated"), dict) else {}
    advanced = saved.get("advanced") if isinstance(saved.get("advanced"), dict) else {}
    if shared and not obliterated.get("base_url"):
        obliterated = {**obliterated, "base_url": shared}
    if shared and not advanced.get("base_url"):
        advanced = {**advanced, "base_url": shared}
    payload["obliterated"] = _mode_row(
        obliterated,
        str(os.environ.get("RUNPOD_OBLITERATED_MODEL") or ""),
        "Obliterated",
        "Qwen Obliterated",
    )
    payload["advanced"] = _mode_row(
        advanced,
        str(os.environ.get("RUNPOD_ADVANCED_MODEL") or ""),
        "Advanced",
        "RunPod Advanced",
    )
    if payload["obliterated"]["configured"] or payload["advanced"]["configured"]:
        payload["reason"] = ""
    elif shared:
        payload["reason"] = "A RunPod chat URL is set, but no Obliterated or Advanced model id is configured."
    return payload


OBLITERATED_PORT = 19123
_DISCOVERY_TTL = 20.0
_discovery_cache: dict = {"at": 0.0, "url": "", "pod": ""}


def _pod_base_url(pod_id: str) -> str:
    return f"https://{pod_id}-{OBLITERATED_PORT}.proxy.runpod.net/v1"


def _running_pods(home: Path, agent: str, opener) -> list[str]:
    """Running pod ids from the RunPod pod list, non-4090 GPUs first."""
    from hermes_swarm import runpod_gen

    try:
        key = runpod_gen._api_key(home, "runpod-expert")
    except Exception:
        key = runpod_gen._api_key(home, agent)
    payload = runpod_gen._get(opener, f"{runpod_gen.REST}/pods", key)
    rows = payload.get("pods") if isinstance(payload.get("pods"), list) else []
    preferred: list[str] = []
    fallback: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        pod_id = str(row.get("id") or "").strip()
        status = str(row.get("status") or row.get("desiredStatus") or "").strip().upper()
        if not pod_id or not re.fullmatch(r"[a-z0-9]+", pod_id) or status != "RUNNING":
            continue
        gpu = row.get("gpu")
        gpu_name = str((gpu.get("id") or gpu.get("displayName") or "") if isinstance(gpu, dict) else (gpu or ""))
        (fallback if "4090" in gpu_name else preferred).append(pod_id)
    return preferred + fallback


def _port_responds(pod_id: str) -> bool:
    """True when the pod's Obliterated proxy answers (401 without a key still means it is up)."""
    from urllib.error import HTTPError
    from urllib.request import urlopen as _direct

    request = Request(
        _pod_base_url(pod_id) + "/models",
        headers={"User-Agent": "Mozilla/5.0"},
        method="GET",
    )
    try:
        with _direct(request, timeout=6) as response:
            return int(getattr(response, "status", 200) or 200) < 500
    except HTTPError as exc:
        return int(exc.code) in (400, 401, 403, 405)
    except Exception:
        return False


def discover_obliterated_base_url(home: Path | None, saved_url: str, *, opener, agent: str = "runpod-expert") -> str:
    """Use the Obliterated endpoint of the pod that is RUNNING now; saved URL only if lookup fails."""
    saved = _clean_url(saved_url)
    if home is None:
        return saved
    now = time.monotonic()
    if _discovery_cache["url"] and now - float(_discovery_cache["at"]) < _DISCOVERY_TTL:
        return str(_discovery_cache["url"])
    try:
        pods = _running_pods(Path(home), agent, opener)
    except Exception:
        return saved
    if not pods:
        return saved
    chosen = pods[0]
    if len(pods) > 1:
        for pod_id in pods:
            if _port_responds(pod_id):
                chosen = pod_id
                break
    url = _pod_base_url(chosen)
    _discovery_cache.update({"at": now, "url": url, "pod": chosen})
    return url


def _is_obliterated(home: Path | None, model: str) -> bool:
    wanted = (model or "").strip()
    if not wanted:
        return False
    try:
        row = load_chat_modes(home)["obliterated"]
    except Exception:
        return False
    return bool(row.get("id")) and row.get("id") == wanted


def mode_for_model(home: Path | None, model: str) -> dict | None:
    wanted = (model or "").strip()
    if not wanted:
        return None
    modes = load_chat_modes(home)
    for name in ("obliterated", "advanced"):
        row = modes[name]
        if row.get("configured") and row.get("id") == wanted:
            if name == "obliterated":
                from urllib.request import urlopen as _direct

                live = discover_obliterated_base_url(home, row.get("base_url") or "", opener=_direct)
                row = {**row, "base_url": live or row.get("base_url")}
            return {"mode": name, **row}
    return None


def chat_url(base_url: str) -> str:
    root = _clean_url(base_url)
    if root.endswith("/chat/completions"):
        return root
    if root.endswith("/v1"):
        return root + "/chat/completions"
    return root + "/v1/chat/completions"


_SECONDS_WORDS = {
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15, "twenty": 20, "twenty-four": 24,
    "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6,
    "sete": 7, "oito": 8, "nove": 9, "dez": 10, "doze": 12, "quinze": 15, "vinte": 20,
}


def duration_from_user_text(text: str) -> float:
    """Seconds requested by the user (e.g. '15 segundos', '1 minuto', '30s'), or 0."""
    low = (text or "").lower()
    low = low.replace("\u00ea", "e").replace("\u00e9", "e")
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:min|mins|minute|minutes|minuto|minutos)\b", low)
    if m:
        try:
            return float(m.group(1).replace(",", ".")) * 60.0
        except ValueError:
            return 0.0
    if re.search(r"\b(?:um|one)\s+(?:minuto|minute)\b", low):
        return 60.0
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:s|sec|secs|second|seconds|segundo|segundos|seg)\b", low)
    if m:
        try:
            return float(m.group(1).replace(",", "."))
        except ValueError:
            return 0.0
    m = re.search(r"\b(two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty|dois|duas|tres|quatro|cinco|seis|sete|oito|nove|dez|doze|quinze|vinte)\s+(?:segundos?|seconds?|secs?)\b", low)
    if m:
        return float(_SECONDS_WORDS.get(m.group(1), 0))
    return 0.0


def user_allows_existing_image(message: str, attachments: list[str] | None = None) -> bool:
    """True only when the user attached an image or explicitly asked to animate an existing one."""
    if attachments:
        return True
    low = (message or "").lower()
    low = low.replace("\u00fa", "u")
    ref = r"(?:this|that|essa|esta|esse|este|last|latest|previous|ultima|ultimo|attached|anexad[ao]|enviad[ao]|anterior|acima|above)"
    img = r"(?:imagem|imagens|image|images|foto|fotos|photo|picture|frame)"
    if re.search(r"\b" + ref + r"\s+" + img + r"\b", low):
        return True
    if re.search(r"\b" + img + r"\s+(?:anexad[ao]|attached|anterior|previous|acima|above|que\s+(?:eu\s+)?(?:mandei|enviei)|i\s+sent)\b", low):
        return True
    if re.search(r"\b(?:animate|animar|anime|anima|use|usar|usa|pegue|pega)\b.{0,60}\b" + ref + r"\b", low):
        return True
    return False


def _same_file(a: str, b: str) -> bool:
    if not a or not b:
        return False
    try:
        return Path(a).resolve() == Path(b).resolve()
    except Exception:
        return str(a) == str(b)


def _note_failure(turn_state, step: str, detail: str) -> None:
    if isinstance(turn_state, dict):
        turn_state.setdefault("failures", []).append(f"{step}: {detail}".strip())


def finalize_runpod_reply(text: str, turn_state: dict, markers: list[str]) -> str:
    """Replace a success-sounding reply with an honest failure report when a generation step failed."""
    failures = list((turn_state or {}).get("failures") or [])
    if not failures:
        return text
    if turn_state.get("video_ok"):
        return text
    if turn_state.get("image_ok") and not turn_state.get("video_requested"):
        return text
    lines = [
        "Generation failed. No substitute media was delivered.",
        "",
        "Telemetry:",
    ]
    lines.extend(f"- {item}" for item in failures)
    if turn_state.get("image_ok") and turn_state.get("generated_image"):
        lines.append(f"- Intermediate image from this turn (not the requested result): {Path(str(turn_state['generated_image'])).name}")
    lines.append("")
    lines.append("Use Retry to send the request again, or Fix Now to ask the agent to diagnose and repair the failed step.")
    return "\n".join(lines)


def _latest_runpod_image(home: Path) -> str:
    root = Path(home) / "media" / "runpod"
    if not root.is_dir():
        return ""
    candidates = sorted(root.rglob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    return str(candidates[0]) if candidates else ""


def user_requests_video(message: str) -> bool:
    """True when the user's message asks for a video/animation."""
    low = (message or "").lower()
    return bool(re.search(r"\b(v[i\u00ed]deos?|clip|clipe|anima[c\u00e7][a\u00e3]o|animation|animar|animate|anime)\b", low))


def user_requests_chained_video(message: str) -> bool:
    """True when the user asks for a longer or chained multi-segment video."""
    low = (message or "").lower()
    if re.search(r"\b(encadead[oa]s?|em\s+cadeia|chained|multi[- ]?segment|m[u\u00fa]ltiplos?\s+segmentos?)\b", low):
        return True
    if re.search(r"\b(v[i\u00ed]deos?\s+(?:mais\s+)?(?:longos?|maiores?)|long(?:er)?\s+videos?)\b", low):
        return True
    return False


_IMAGE_MARKER_PATH = re.compile(r"\[\[herdz-image:([^\]]+)\]\]")



# ---- Qwen-Image-Edit-2511 reference-photo generation (fast 4-step Lightning by default) ----
QWEN_EDIT_SYSTEM_NOTE = (
    " Reference-photo generation with Qwen-Image-Edit-2511: when the operator attaches a reference photo and mentions "
    "Qwen, Qwen-Image-Edit, foto de referencia or reference photo (and does not ask for a LoRA), call runpod_generate_image "
    "with reference_image_path set to the attached file path and engine='qwen'. Use mode='fast' (4-step Lightning) by default "
    "and mode='quality' (20 steps) only when the operator explicitly asks for Quality or 20 steps. "
    "Write each prompt in English describing the new scene, starting with 'photo of the same person from the reference image'. "
    "Then reply with the count and the [[herdz-image:...]] lines."
)
def _qwen_edit_script() -> str:
    """Locate the Qwen-Image-Edit helper without baking a host username into the repo."""
    env = os.environ.get("HERDZ_QWEN_EDIT_SCRIPT", "").strip()
    if env:
        return env
    here = Path(__file__).resolve()
    candidates = [
        here.parents[2] / "scripts" / "qwen_image_edit.py",
        Path.home() / "hermes-deploy" / "scripts" / "qwen_image_edit.py",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return str(candidates[0])


QWEN_EDIT_SCRIPT = _qwen_edit_script()
_QWEN_EDIT_RE = re.compile(
    r"\bqwen(?:[\s_-]*image)?(?:[\s_-]*edit)?\b|foto\s+de\s+refer[e\u00ea]ncia|imagem\s+de\s+refer[e\u00ea]ncia|reference\s+(?:photo|image|picture|pic)",
    re.IGNORECASE,
)
_QWEN_QUALITY_RE = re.compile(r"\bquality\b|\bqualidade\b|\b(?:20|trinta|thirty)[\s-]*steps?\b|\b20\s*passos\b|\badvanced\b", re.IGNORECASE)
_LORA_WORD_RE = re.compile(r"\bloras?\b", re.IGNORECASE)


def _host_path(home: Path, value: str) -> str:
    """Map a container path (/opt/data/...) to the host path (/srv/hermes/...) when needed."""
    text = str(value or "").strip().strip('"').strip("'")
    if not text:
        return ""
    if Path(text).is_file():
        return text
    root = os.environ.get("HERMES_CONTAINER_HOME", "/opt/data").rstrip("/")
    if text == root or text.startswith(root + "/"):
        cand = Path(home) / text[len(root):].lstrip("/")
        if cand.is_file():
            return str(cand)
    return text


def qwen_edit_request(message: str) -> str:
    """Return 'fast' or 'quality' when the message asks for Qwen / reference-photo generation without a LoRA."""
    raw = (message or "").strip()
    if not raw or not _QWEN_EDIT_RE.search(raw):
        return ""
    if _LORA_WORD_RE.search(raw) and not re.search(r"\bqwen", raw, re.IGNORECASE):
        return ""
    if _LORA_WORD_RE.search(raw) and re.search(r"trein|train", raw, re.IGNORECASE):
        return ""
    return "quality" if _QWEN_QUALITY_RE.search(raw) else "fast"


QWEN_SINGLE_FRAME_NOTE = (
    "Single full-frame photograph of one subject, natural composition, not a collage, grid, triptych or split screen."
)
# Identity lock used by the faithful Tesflawless batches (AN-78): keeps face, skin tone and hair from the reference.
QWEN_IDENTITY_LOCK = (
    "She is the exact same woman as in the reference photo, with the same face, same facial features, "
    "same skin tone and the same hair color, length and hairstyle, same body. "
    "Single full-frame candid smartphone photo, natural home lighting, real skin texture, unposed."
)
QWEN_IDENTITY_NEGATIVE = (
    "plastic skin, airbrushed, waxy, oversmoothed, CGI, 3d render, cartoon, doll, beauty filter, studio lighting, "
    "glamour retouch, deformed, extra limbs, text, watermark, changed hair, changed hairstyle, changed skin tone, different person"
)
QWEN_VARIATIONS = (
    "",
    "Candid three-quarter angle, relaxed natural posture.",
    "Slightly closer medium shot, subtle shift in pose.",
    "Natural turned pose, looking slightly over the shoulder.",
    "Gentle side angle, weight shifted to one side, candid moment.",
    "Slightly wider framing, natural stance, soft candid expression.",
    "Medium close shot, head tilted slightly, relaxed shoulders.",
    "Candid shot from a slightly lower angle, natural body shift.",
)
_QWEN_NUM = (
    r"(?:\d{1,2}|uma?|dois|duas|tr[e\u00ea]s|quatro|cinco|seis|sete|oito|nove|dez|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|some|algumas?|v[a\u00e1]rias?|mais|more|a\s+few)"
)
_QWEN_IMG_NOUN = r"(?:imagens|imagem|fotos|foto|images|image|pictures|picture|pics|pic|photos|photo|retratos|renders)"
_QWEN_META_PATTERNS = [
    # Gere 3 imagens / Gera duas fotos / Generate 3 images / crie mais fotos
    re.compile(
        r"\b(?:me\s+)?(?:gera|gere|gerar|faz|fa[c\u00e7]a|fazer|cria|crie|criar|quero|manda|generate|make|create|render|draw|give\s+me)"
        r"(?:\s+" + _QWEN_NUM + r")?(?:\s+" + _QWEN_IMG_NOUN + r")?\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*" + _QWEN_NUM + r"\s+" + _QWEN_IMG_NOUN + r"\b", re.IGNORECASE),
    re.compile(r"\b" + _QWEN_NUM + r"\s+(?:imagens|fotos|images|pictures|pics|photos)\b", re.IGNORECASE),
    # engine / reference / mode triggers
    re.compile(r"\b(?:com\s+o\s+|usando\s+o\s+|usando\s+|with\s+|via\s+|pelo\s+|no\s+|use\s+|using\s+|usa\s+o\s+)?qwen(?:[\s_-]*image)?(?:[\s_-]*edit)?(?:[\s_-]*2511)?\b", re.IGNORECASE),
    re.compile(r"(?:\b(?:com|usando|usando\s+a|usando\s+a\s+mesma|with|use|using)\s+(?:a\s+|the\s+|this\s+|same\s+|mesma\s+)?)?\b(?:foto|imagem)\s+de\s+refer[e\u00ea]ncia\b", re.IGNORECASE),
    re.compile(r"(?:\b(?:with|using|use)\s+(?:the\s+|this\s+|same\s+)?)?\breference\s+(?:photo|picture|pic)\b", re.IGNORECASE),
    re.compile(r"\b(?:in\s+|modo\s+|mode\s+)?(?:quality|qualidade|fast|r[a\u00e1]pido|advanced)\b(?:\s+mode|\s+modo)?|\b(?:20|trinta|thirty)[\s-]*steps?\b|\b20\s*passos\b|\b4[\s-]*steps?\b", re.IGNORECASE),
    re.compile(r"\b(?:por\s+favor|please|pra\s+mim|para\s+mim|for\s+me)\b", re.IGNORECASE),
    re.compile(r"\b(?:outra|mais\s+uma|another|one\s+more|again|de\s+novo|novamente)\b(?=\s*(?:[:,]|$|\busando\b|\bwith\b|\bcom\b))", re.IGNORECASE),
    re.compile(r"\b(?:usando|using)\s+(?:a|o|the)\b(?=\s*[:,])", re.IGNORECASE),
]


def clean_qwen_scene_prompt(message: str) -> str:
    """Remove count / engine / reference / mode meta phrasing and keep only the scene description."""
    text = (message or "").strip()
    text = re.sub(r"(/[^\s\]]+\.(?:png|jpe?g|webp))", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\[\[herdz-image:[^\]]+\]\]", " ", text)
    try:
        from hermes_swarm.saved_refs import strip_ref_phrases

        text = strip_ref_phrases(text)
    except Exception:
        pass
    for pattern in _QWEN_META_PATTERNS:
        text = pattern.sub(" ", text)
    text = re.sub(r"\s+", " ", text)
    # drop leftover connectors / punctuation at the edges: "Gere 3 imagens com o Qwen: cena" -> "cena"
    edge_punct = r"^[\s:,.\-;!?]+|[\s:,.\-;!?]+$"
    edge_word_start = re.compile(r"^(?:com|usando|with|using|and)\b[\s:,.\-;!]*", re.IGNORECASE)
    edge_word_end = re.compile(r"[\s:,.\-;!]*\b(?:com|usando|with|using|e|and|de|da|do)\b$", re.IGNORECASE)
    for _ in range(5):
        before = text
        text = re.sub(edge_punct, "", text)
        text = edge_word_start.sub("", text)
        text = edge_word_end.sub("", text)
        if text == before:
            break
    text = re.sub(r"\s+([,.:;])", r"\1", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" \t:,.-;!")
    return text


def _qwen_edit_prompts(message: str, count: int, llm_call=None) -> list[str]:
    scene = clean_qwen_scene_prompt(message)
    if scene:
        scene = translate_qwen_scene(scene, llm_call)
    if not scene:
        scene = "candid photo of the same person from the reference image, natural skin texture, soft daylight"
    if not re.match(r"^(?:photo|photograph|candid|a\s+photo)\b", scene, re.IGNORECASE):
        scene = "Photo of the same person from the reference image: " + scene
    count = max(1, int(count or 1))
    rows: list[str] = []
    for index in range(count):
        variation = QWEN_VARIATIONS[index % len(QWEN_VARIATIONS)] if count > 1 else ""
        parts = [scene.rstrip(" .") + "."]
        if variation:
            parts.append(variation)
        if "exact same woman as in the reference photo" not in scene.lower():
            parts.append(QWEN_IDENTITY_LOCK)
        parts.append(QWEN_SINGLE_FRAME_NOTE)
        rows.append(" ".join(parts))
    return rows


def vary_qwen_prompts(prompts: list[str], llm_call=None) -> list[str]:
    """Tool-supplied prompts: clean meta phrasing, enforce single frame, vary duplicates when count > 1."""
    rows = [str(p).strip() for p in prompts or [] if str(p).strip()]
    if not rows:
        return rows
    cleaned = []
    for row in rows:
        if re.match(r"^(?:photo|photograph|candid|a\s+photo)\b", row, re.IGNORECASE):
            scene = row  # already an English scene prompt written by the model
        else:
            scene = clean_qwen_scene_prompt(row) or row
        cleaned.append(translate_qwen_scene(scene, llm_call) or scene)
    out: list[str] = []
    many = len(cleaned) > 1
    for index, scene in enumerate(cleaned):
        duplicated = many and cleaned.count(scene) > 1
        variation = QWEN_VARIATIONS[index % len(QWEN_VARIATIONS)] if duplicated else ""
        parts = [scene.rstrip(" .") + "."]
        if variation and variation.lower() not in scene.lower():
            parts.append(variation)
        if "not a collage" not in scene.lower():
            parts.append(QWEN_SINGLE_FRAME_NOTE)
        out.append(" ".join(parts))
    return out


# ---- Qwen NSFW (MCNL LoRA) + faithful English prompt translation ----
_QWEN_NSFW_KEYWORD_RE = re.compile(
    r"\b(?:nsfw|adult[oa]?s?|er[o\u00f3]tic[oa]s?|nudez|nud[eoa]s?|nuas?|pelad[oa]s?|topless|sem\s+roupa|"
    r"sem\s+calcinha|sem\s+suti[a\u00e3]|calcinhas?|panties|thong|fio[-\s]?dental|lingerie|suti[a\u00e3]|bra|"
    r"seios?|peitos?|peitud[ao]|mamilos?|nipples?|bunda|bumbum|naked|explicit[oa]?|"
    r"sensual|sexy|provocante|onlyfans|18\+)\b",
    re.IGNORECASE,
)


def qwen_nsfw_keywords(text: str) -> bool:
    return bool(_QWEN_NSFW_KEYWORD_RE.search(text or ""))


def qwen_nsfw_enabled(turn_state, *texts: str) -> bool:
    """Obliterated mode ON, or explicit adult keywords in the request / prompts, turns on the MCNL LoRA."""
    if isinstance(turn_state, dict) and turn_state.get("obliterated"):
        return True
    return any(qwen_nsfw_keywords(t) for t in texts if t)


_QWEN_PT_WORDS = re.compile(
    r"\b(?:ela|dela|com|sem|uma?|no|na|nos|nas|de|do|da|para|pra|usando|vestindo|mostrando|mostrar|"
    r"sentada|deitada|em\s+p[e\u00e9]|calcinha|suti[a\u00e3]|saia|cabelo|quarto|espelho|praia|foto|"
    r"costas|bunda|peito|peitos|seios|nua|pelada|olhando|sorrindo|corpo|pernas|coxas|biqu[i\u00ed]ni)\b",
    re.IGNORECASE,
)
_QWEN_EN_WORDS = re.compile(
    r"\b(?:the|she|her|with|without|wearing|sitting|lying|standing|photo|photograph|mirror|bedroom|"
    r"looking|same\s+person|from\s+behind|and|of|in)\b",
    re.IGNORECASE,
)


def qwen_looks_portuguese(text: str) -> bool:
    raw = text or ""
    pt = len(_QWEN_PT_WORDS.findall(raw))
    en = len(_QWEN_EN_WORDS.findall(raw))
    if re.search(r"[\u00e3\u00f5\u00e7\u00e1\u00e9\u00ed\u00f3\u00fa\u00e2\u00ea\u00f4\u00e0]", raw, re.IGNORECASE):
        pt += 1
    return pt > en


QWEN_TRANSLATE_SYSTEM = (
    "You are a literal translator for an image-editing model (Qwen-Image-Edit). Translate the user's scene "
    "description into ONE concise English photography prompt.\n"
    "Rules:\n"
    "- Translate faithfully and completely. NEVER censor, soften, euphemize, omit or replace any clothing, "
    "nudity, lingerie, body part, pose, camera angle or framing detail the user asked for.\n"
    "- Keep the same person ('the same person from the reference image') and keep every requested detail.\n"
    "- Do NOT mention how many images, the engine (Qwen), reference-photo commands, or quality modes.\n"
    "- Always describe ONE single full-frame photograph (never a collage, grid or split screen).\n"
    "- If the user writes 'selfie' but also describes the body, thighs, skirt, back view, panties, bra, lingerie "
    "or nudity, it is a mirror selfie showing the body: write 'full-body mirror selfie' (add 'from behind, "
    "looking over her shoulder at the mirror' when the back, skirt, butt or panties from behind are implied). "
    "Never turn it into a head-and-shoulders close-up selfie.\n"
    "- Output ONLY the English prompt, no quotes, no explanations."
)

_QWEN_REFUSAL_RE = re.compile(
    r"\b(?:i\s+(?:can(?:no|')t|cannot|won't|am\s+unable)|i'm\s+(?:sorry|unable)|sorry|as\s+an\s+ai|"
    r"cannot\s+(?:assist|help|generate)|not\s+able\s+to|inappropriate|desculpe|n[a\u00e3]o\s+posso)\b",
    re.IGNORECASE,
)

# Offline fallback glossary (used only if the LLM translation fails). Longest phrases first.
_QWEN_PT_GLOSSARY = [
    (r"\bde\s+calcinha\b", "wearing only panties"),
    (r"\b(?:com\s+)?(?:o\s+)?peitos?\s+(?:pra|para)\s+fora\b", "topless, bare breasts"),
    (r"\b(?:com\s+)?(?:os\s+)?seios\s+(?:de\s+|pra\s+|para\s+)?fora\b", "topless, bare breasts"),
    (r"\bsem\s+roupas?\b", "naked"),
    (r"\bsem\s+calcinha\b", "without panties"),
    (r"\bsem\s+suti[a\u00e3]\b", "without a bra"),
    (r"\bde\s+costas\b", "from behind"),
    (r"\bde\s+frente\b", "facing the camera"),
    (r"\bde\s+lado\b", "from the side"),
    (r"\b(?:de\s+)?corpo\s+(?:todo|inteiro)\b", "full body"),
    (r"\bno\s+espelho\b", "in the mirror"),
    (r"\bno\s+quarto\b", "in the bedroom"),
    (r"\bna\s+cama\b", "on the bed"),
    (r"\bna\s+praia\b", "on the beach"),
    (r"\bno\s+banheiro\b", "in the bathroom"),
    (r"\bde\s+biqu[i\u00ed]ni\b", "wearing a bikini"),
    (r"\bde\s+lingerie\b", "wearing lingerie"),
    (r"\bcalcinhas?\b", "panties"),
    (r"\bsuti[a\u00e3]\b", "bra"),
    (r"\bsaia\b", "skirt"),
    (r"\bbunda\b", "butt"),
    (r"\bbumbum\b", "butt"),
    (r"\bcoxas\b", "thighs"),
    (r"\bpernas\b", "legs"),
    (r"\bpeitos?\b", "breasts"),
    (r"\bseios?\b", "breasts"),
    (r"\bnua\b", "naked"),
    (r"\bpelada\b", "naked"),
    (r"\bsentada\b", "sitting"),
    (r"\bdeitada\b", "lying"),
    (r"\bem\s+p[e\u00e9]\b", "standing"),
    (r"\bolhando\b", "looking"),
    (r"\bsorrindo\b", "smiling"),
    (r"\bcabelo\b", "hair"),
    (r"\bespelho\b", "mirror"),
    (r"\bquarto\b", "bedroom"),
    (r"\bcama\b", "bed"),
    (r"\bpraia\b", "beach"),
    (r"\bmostr(?:ando|ar|e)\b", "showing"),
    (r"\bvestindo\b", "wearing"),
    (r"\busando\b", "wearing"),
    (r"\bdela\b", "her"),
    (r"\bela\b", "she"),
    (r"\bcom\b", "with"),
    (r"\bsem\b", "without"),
    (r"\buma?\b", "a"),
    (r"\be\b", "and"),
    (r"\bno\b", "in the"),
    (r"\bna\b", "in the"),
    (r"\bcarro\b", "car"),
    (r"\bda\b", "of"),
    (r"\bdo\b", "of"),
    (r"\bpara\b", "to"),
    (r"\bpra\b", "to"),
    (r"\bvermelh[oa]s?\b", "red"),
    (r"\bpret[oa]s?\b", "black"),
    (r"\bbranc[oa]s?\b", "white"),
    (r"\baz(?:ul|uis)\b", "blue"),
    (r"\brosas?\b", "pink"),
    (r"\bverdes?\b", "green"),
    (r"\bamarel[oa]s?\b", "yellow"),
    (r"\bdourad[oa]s?\b", "gold"),
    (r"\bsof[aá]\b", "sofa"),
    (r"\blendo\b", "reading"),
    (r"\blivros?\b", "book"),
    (r"\bvestido\b", "dress"),
    (r"\bblusa\b", "top"),
    (r"\bshorts\b", "shorts"),
    (r"\bcadeira\b", "chair"),
    (r"\bjanela\b", "window"),
    (r"\bpiscina\b", "pool"),
    (r"\bna\s+frente\s+d[oa]\b", "in front of the"),
]


def fallback_translate_qwen_scene(scene: str) -> str:
    text = scene or ""
    for pattern, repl in _QWEN_PT_GLOSSARY:
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", text).strip()


# Faithfulness guard: the abliterated chat model still tends to "dress" explicit requests
# (e.g. 'de calcinha com o peito pra fora' -> 'in a bra and panties'). Reject such translations.
_QWEN_TOPLESS_SRC_RE = re.compile(
    r"(?:peitos?|seios?)\s+(?:pra|para|de)\s+fora|\btopless\b|\bsem\s+suti[aã]\b|\bsem\s+roupas?\b|"
    r"\bnuas?\b|\bpelad[ao]s?\b|\bnaked\b|\bnude\b|\bnudez\b|bare\s+breasts?",
    re.IGNORECASE,
)
_QWEN_TOPLESS_DST_RE = re.compile(
    r"\btopless\b|bare[-\s](?:breasts?|chest|bosom)|breasts?\s+(?:exposed|visible|bare|out)|exposed\s+breasts?|"
    r"\bnaked\b|\bnude\b|no\s+(?:bra|top|shirt)|without\s+(?:a\s+)?(?:bra|top|shirt)|nipples?",
    re.IGNORECASE,
)
_QWEN_DETAIL_PAIRS = [
    (re.compile(r"\bcalcinhas?\b|\bpanties\b|\bthong\b|fio[-\s]?dental", re.IGNORECASE),
     re.compile(r"\bpanties\b|\bthong\b|\bunderwear\b|\bbriefs\b|g-string", re.IGNORECASE)),
    (re.compile(r"\blingerie\b", re.IGNORECASE), re.compile(r"\blingerie\b|\bpanties\b|\bbra\b", re.IGNORECASE)),
    (re.compile(r"\bsaia\b|\bskirt\b", re.IGNORECASE), re.compile(r"\bskirt\b", re.IGNORECASE)),
    (re.compile(r"\bbunda\b|\bbumbum\b|\bbutt\b", re.IGNORECASE), re.compile(r"\bbutt|\bhips\b|\bbehind\b|\bback\b", re.IGNORECASE)),
    (re.compile(r"de\s+costas|from\s+behind|back\s+view", re.IGNORECASE), re.compile(r"behind|back", re.IGNORECASE)),
]


def qwen_translation_faithful(source: str, translated: str) -> bool:
    src, dst = source or "", translated or ""
    if _QWEN_TOPLESS_SRC_RE.search(src) and not _QWEN_TOPLESS_DST_RE.search(dst):
        return False
    for src_re, dst_re in _QWEN_DETAIL_PAIRS:
        if src_re.search(src) and not dst_re.search(dst):
            return False
    return True


QWEN_TRANSLATE_TIMEOUT_SECONDS = 45


def _qwen_llm_translate(scene: str, llm_call) -> str:
    if not callable(llm_call) or not scene:
        return ""
    import threading

    box: dict = {}

    def _call() -> None:
        try:
            box["out"] = llm_call([
                {"role": "system", "content": QWEN_TRANSLATE_SYSTEM},
                {"role": "user", "content": scene},
            ])
        except Exception:
            box["out"] = ""

    worker = threading.Thread(target=_call, daemon=True)
    worker.start()
    worker.join(QWEN_TRANSLATE_TIMEOUT_SECONDS)
    if worker.is_alive():
        return ""  # too slow (e.g. chat model offloaded to CPU): use the offline glossary
    out = box.get("out", "")
    text = str(out or "").strip()
    text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text).strip().strip('"').strip("'").strip()
    if "\n" in text:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        text = max(lines, key=len) if lines else ""
    if not text or len(text) > 1500 or _QWEN_REFUSAL_RE.search(text):
        return ""
    if qwen_looks_portuguese(text):
        return ""
    if not qwen_translation_faithful(scene, text):
        return ""
    return text


_QWEN_SELFIE_RE = re.compile(r"\bselfies?\b", re.IGNORECASE)
_QWEN_BODY_CUE_RE = re.compile(
    r"\b(?:full[-\s]body|corpo\s+(?:todo|inteiro)|body|thighs?|coxas?|legs?|pernas?|skirt|saia|from\s+behind|"
    r"back\s+view|de\s+costas|costas|panties|calcinha|thong|bra|suti[a\u00e3]|lingerie|butt|bunda|bumbum|"
    r"topless|naked|nude|nua|breasts?|peitos?|seios?|hips?|quadril)\b",
    re.IGNORECASE,
)
_QWEN_BACK_CUE_RE = re.compile(
    r"\b(?:from\s+behind|back\s+view|de\s+costas|costas|skirt|saia|butt|bunda|bumbum|over\s+(?:her|the)\s+shoulder)\b",
    re.IGNORECASE,
)


def fix_qwen_selfie_framing(scene: str) -> str:
    """'Selfie' plus body/clothing details must not become a head-and-shoulders crop."""
    text = (scene or "").strip()
    if not _QWEN_SELFIE_RE.search(text) or not _QWEN_BODY_CUE_RE.search(text):
        return text
    if re.search(r"full[-\s]body\s+mirror\s+selfie", text, re.IGNORECASE):
        if _QWEN_BACK_CUE_RE.search(text) and "from behind" not in text.lower():
            text = re.sub(r"(full[-\s]body\s+mirror\s+selfie)", r"\1 from behind, looking over her shoulder at the mirror", text, count=1, flags=re.IGNORECASE)
        return text
    back = bool(_QWEN_BACK_CUE_RE.search(text))
    phrase = "full-body mirror selfie"
    if back:
        phrase += " from behind, looking over her shoulder at the mirror"
    phrase += ", showing her body"
    text = re.sub(r"\bmirror\s+(?=selfies?\b)", "", text, count=1, flags=re.IGNORECASE)
    text = _QWEN_SELFIE_RE.sub("\x00", text, count=1)
    text = _QWEN_SELFIE_RE.sub("", text)
    text = text.replace("\x00", phrase)
    text = re.sub(r"\s+([,.:;])", r"\1", text)
    text = re.sub(r",\s*,", ",", text)
    return re.sub(r"\s{2,}", " ", text).strip(" ,.:;-")


def translate_qwen_scene(scene: str, llm_call=None) -> str:
    """Faithful English scene for Qwen: LLM translation when not English, offline glossary fallback, framing fix."""
    text = (scene or "").strip()
    if not text:
        return text
    if qwen_looks_portuguese(text):
        translated = _qwen_llm_translate(text, llm_call)
        text = translated or fallback_translate_qwen_scene(text)
    return fix_qwen_selfie_framing(text)

def _run_qwen_edit(home: Path, agent: str, ref: str, prompts: list[str], mode: str, turn_state, opener, nsfw: bool | None = None) -> tuple[str, list[str]]:
    import importlib.util

    markers: list[str] = []
    ref = _host_path(Path(home), ref)
    if not ref or not Path(ref).is_file():
        return "Error: reference photo not found on the server.", markers
    try:
        spec = importlib.util.spec_from_file_location("herdz_qwen_image_edit", QWEN_EDIT_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        is_cancelled = turn_state.get("is_cancelled") if isinstance(turn_state, dict) else None
        if nsfw is None:
            user_msg = str(turn_state.get("user_message") or "") if isinstance(turn_state, dict) else ""
            nsfw = qwen_nsfw_enabled(turn_state, user_msg, *prompts)
        res = mod.generate_qwen_edit(
            Path(home), agent or "runpod-expert", ref, prompts, opener=opener, mode=mode or "fast", is_cancelled=is_cancelled,
            nsfw=bool(nsfw),
            negative=QWEN_IDENTITY_NEGATIVE,
        )
    except Exception as exc:
        msg = f"Qwen-Image-Edit failed: {type(exc).__name__}: {str(exc)[:300]}"
        if isinstance(turn_state, dict):
            turn_state["image_failed"] = True
            _note_failure(turn_state, "qwen_image_edit", msg[:300])
        return msg, markers
    paths = res.get("paths") or []
    if isinstance(turn_state, dict) and paths:
        turn_state["generated_image"] = str(paths[-1])
        turn_state["image_failed"] = False
        turn_state["image_ok"] = True
    text = str(res.get("text") or "")
    markers.extend(re.findall(r"\[\[herdz-(?:image|video|zip):[^\]]+\]\]", text))
    # Clean output convention: the chat reply carries only the generated image markers.
    image_markers = re.findall(r"\[\[herdz-image:[^\]]+\]\]", text)
    if image_markers:
        return "\n".join(dict.fromkeys(image_markers)), markers
    return text.strip(), markers

def _saved_refs_enabled(agent: str) -> bool:
    return "runpod" in str(agent or "").lower()


def _resolve_saved_ref(home: Path, agent: str, message: str, *, conversation: str = "", saved_ref: str = "", has_attachments: bool = False) -> dict:
    try:
        from hermes_swarm.saved_refs import resolve_chat_ref

        return resolve_chat_ref(
            Path(home), agent, message, conversation=conversation, saved_ref=saved_ref, has_attachments=has_attachments,
        )
    except Exception:
        return {}


def _strip_saved_ref_phrases(message: str) -> str:
    try:
        from hermes_swarm.saved_refs import strip_ref_phrases

        return strip_ref_phrases(message)
    except Exception:
        return message


def _remember_saved_ref(home: Path, agent: str, path: str, conversation: str, turn_state) -> None:
    """Remember the reference photo used in this turn so "mesma foto" / "same ref" can reuse it."""
    if not _saved_refs_enabled(agent):
        return
    try:
        from hermes_swarm.saved_refs import remember_last

        label = str((turn_state or {}).get("saved_ref_label") or "") if isinstance(turn_state, dict) else ""
        remember_last(Path(home), agent, _host_path(Path(home), path), conversation=conversation, label=label, ref_id=str((turn_state or {}).get("saved_ref_id") or "") if isinstance(turn_state, dict) else "")
    except Exception:
        return


def _image_attachments(home: Path, message: str, attachments: list[str] | None = None) -> list[str]:
    """Image files attached to this request (explicit list, or paths cited in the message)."""
    found: list[str] = []
    for item in attachments or []:
        mapped = _host_path(Path(home), str(item))
        if Path(mapped).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} and Path(mapped).is_file():
            found.append(mapped)
    for rel in _IMAGE_MARKER_PATH.findall(message or ""):
        for base in (Path(home) / "media", Path(home)):
            cand = base / rel.strip()
            if cand.is_file():
                found.append(str(cand))
                break
    for m in re.finditer(r"(/[^\s\]\[]+\.(?:png|jpe?g|webp))", message or "", re.IGNORECASE):
        mapped = _host_path(Path(home), m.group(1))
        if Path(mapped).is_file():
            found.append(mapped)
    return list(dict.fromkeys(found))


def character_for_request(message: str, history: list[dict] | None = None, hint: str = "") -> str:
    """Character LoRA id for the request: 'sophie' or 'greta' (default greta)."""
    def pick(text: str) -> str:
        low = (text or "").lower()
        s, gr = low.rfind("sophie"), low.rfind("greta")
        if s < 0 and gr < 0:
            return ""
        return "sophie" if s > gr else "greta"
    found = pick(message)
    if found:
        return found
    h = (hint or "").strip()
    if h:
        hl = h.lower()
        if "sophie" in hl:
            return "sophie"
        if "greta" in hl:
            return "greta"
        return h
    for turn in reversed(history or []):
        found = pick(str((turn or {}).get("content") or ""))
        if found:
            return found
    return "greta"



CRAFT_TIMEOUT_SECONDS = 90  # per Qwen craft call; batch chunks use 1 retry (max 2 calls)


def _llm_crafter(url: str, model: str, secret: str, opener):
    """Build an llm_call(messages) that uses the same active RunPod chat model (e.g. Obliterated)."""
    if not url or not model:
        return None

    def call(messages: list[dict]) -> str:
        body = {"model": model, "messages": messages, "temperature": 0.7, "max_tokens": 2200, "stream": False}
        headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        request = Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with opener(request, timeout=CRAFT_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices:
            return ""
        msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
        return str((msg or {}).get("content") or "")

    return call


def _craft_for_turn(ts: dict, *, kind: str, tool_prompts: list[str], character: str, home: Path, count: int = 1) -> dict:
    """Craft clean English visual prompts for this turn (cached per kind)."""
    from hermes_swarm.runpod_prompt import craft_prompts, requested_image_count

    cache = ts.setdefault("crafted", {})
    key = f"{kind}:{count}"
    if key in cache:
        return cache[key]
    user = str(ts.get("user_message") or "").strip()
    if kind != "video" and not count:
        count = requested_image_count(user)
    if not user:
        user = "\n".join(tool_prompts)
    if callable(ts.get("llm_call")):
        _prepare_planning_gpu(home, ts)
    try:
        result = craft_prompts(
            user,
            character=character,
            kind=kind,
            count=count or 1,
            tool_prompts=tool_prompts,
            history=ts.get("history") if isinstance(ts.get("history"), list) else None,
            home=home,
            llm_call=ts.get("llm_call"),
        )
    except Exception:
        result = {"image_prompt": (tool_prompts[0] if tool_prompts else user), "motion_prompt": "", "image_prompts": tool_prompts or [user], "source": "error"}
    cache[key] = result
    try:
        from hermes_swarm.runpod_gen import record_prompt_in_run_log

        lines = []
        if kind == "video":
            lines.append("Stage 1 image prompt: " + str(result.get("image_prompt") or ""))
            lines.append("Stage 2 motion prompt: " + str(result.get("motion_prompt") or ""))
        else:
            for i, item in enumerate(result.get("image_prompts") or [], start=1):
                lines.append(f"Image prompt {i}: {item}")
        record_prompt_in_run_log(home, ts.get("agent") or "runpod-expert", "Prompt crafted (" + str(result.get("source") or "") + ")", "\n".join(lines))
    except Exception:
        pass
    return result

def looks_bad(text: str) -> bool:
    from hermes_swarm.runpod_prompt import looks_portuguese_or_chat

    return looks_portuguese_or_chat(text)


def _english_motion(ts: dict, motion: str, home: Path) -> str:
    motion = (motion or "").strip()
    user = str((ts or {}).get("user_message") or "").strip()
    if not user or not (looks_bad(motion) or motion == user or not motion):
        return motion
    vid_char = character_for_request(user, ts.get("history"))
    crafted = _craft_for_turn(ts, kind="video", tool_prompts=[motion] if motion else [], character=vid_char, home=Path(home))
    return str(crafted.get("motion_prompt") or motion).strip() or motion


def _source_image_prompt(turn_state: dict | None, fallback: str = "") -> str:
    """English visual prompt for the video's source image (crafted), never the raw chat message."""
    ts = turn_state if isinstance(turn_state, dict) else {}
    crafted = ts.get("crafted_video") if isinstance(ts.get("crafted_video"), dict) else None
    if crafted and str(crafted.get("image_prompt") or "").strip():
        return str(crafted["image_prompt"]).strip()[:1800]
    return (fallback or str(ts.get("user_message") or "")).strip()[:1800]


def _relative_media(home: Path, path: str) -> str:
    try:
        return str(Path(path).resolve().relative_to((Path(home) / "media").resolve()))
    except Exception:
        return Path(path).name


def _run_prompt_to_video(
    home: Path,
    agent: str,
    turn_state: dict | None,
    *,
    opener,
    motion_prompt: str = "",
    duration_seconds: float = 0,
    lora_hint: str = "",
    chained: bool = False,
    segment_prompts: list[str] | None = None,
    reference_image_path: str = "",
) -> tuple[str, list[str]]:
    """Run 'prompt-to-image-to-video' (<=6s) or 'prompt-to-chained-video' (>6s / chained) with honest telemetry."""
    from hermes_swarm.runpod_gen import CHAINED_VIDEO_DEFAULT_SECONDS, SINGLE_VIDEO_MAX_SECONDS, generate_video_from_prompt

    markers: list[str] = []
    ts = turn_state if isinstance(turn_state, dict) else {}
    ts["video_requested"] = True
    dur = float(ts.get("user_duration") or 0) or float(duration_seconds or 0)
    clean_seg_prompts = [str(p).strip() for p in (segment_prompts or []) if str(p).strip()]
    use_chained = bool(chained or ts.get("user_wants_chained") or dur > SINGLE_VIDEO_MAX_SECONDS or len(clean_seg_prompts) >= 2)
    if use_chained and dur <= SINGLE_VIDEO_MAX_SECONDS:
        dur = CHAINED_VIDEO_DEFAULT_SECONDS
    wf_name = "prompt-to-chained-video" if use_chained else "prompt-to-image-to-video"
    ts["workflow"] = wf_name
    if ts.get("image_failed"):
        msg = "Error: source image generation failed earlier in this turn; video not generated."
        _note_failure(ts, "runpod_generate_chained_video" if use_chained else "runpod_generate_video", msg)
        return msg, markers
    if ts.get("auto_flow_ran"):
        return f"Error: the {wf_name} workflow already ran in this turn.", markers
    ts["auto_flow_ran"] = True
    lora = character_for_request(str(ts.get("user_message") or ""), ts.get("history"), lora_hint)
    tool_drafts = [p for p in [motion_prompt] + clean_seg_prompts if p]
    ts["crafted_video"] = _craft_for_turn(ts, kind="video", tool_prompts=tool_drafts, character=lora, home=Path(home))
    image_prompt = _source_image_prompt(ts, motion_prompt)
    crafted_motion = str(ts["crafted_video"].get("motion_prompt") or "").strip()
    if crafted_motion:
        motion_prompt = crafted_motion
        if clean_seg_prompts:
            clean_seg_prompts = [crafted_motion if looks_bad(p) else p for p in clean_seg_prompts]
    res = generate_video_from_prompt(
        home,
        agent,
        image_prompt,
        motion_prompt or image_prompt,
        opener=opener,
        lora_name=lora,
        duration_seconds=dur,
        reference_image_path=(reference_image_path or "").strip(),
        chained=use_chained,
        segment_prompts=clean_seg_prompts or None,
    )
    image_path = str(res.get("image_path") or "")
    if image_path:
        ts["generated_image"] = image_path
        ts["image_ok"] = True
        ts["image_failed"] = False
        markers.append(f"[[herdz-image:{_relative_media(home, image_path)}]]")
    if res.get("stage") == "image" and not res.get("ok"):
        ts["image_failed"] = True
        err = str(res.get("error") or "no image returned")
        _note_failure(ts, f"runpod_generate_image (workflow {wf_name}, stage 1/2: source image from prompt)", err)
        return f"Error: stage 1/2 (source image from prompt) failed: {err}. Video was not generated.", markers
    text = str(res.get("text") or "")
    found = re.findall(r"\[\[herdz-(?:image|video|zip):[^\]]+\]\]", text)
    if res.get("ok"):
        ts["video_ok"] = True
        markers.extend(m for m in found if m not in markers)
        if use_chained:
            segs = int(res.get("segments") or 0)
            approx = float(res.get("approx_seconds") or 0)
            return (
                f"Workflow {wf_name}: source image generated from the prompt ({Path(image_path).name}, character '{lora}'), "
                f"then chained across {segs} Wan 2.2 segments (~{approx:.1f}s).\n{text}"
            ), markers
        return (f"Workflow prompt-to-image-to-video: source image generated from the prompt ({Path(image_path).name}, character '{lora}'), "
                f"then animated with Wan 2.2 image-to-video.\n{text}"), markers
    err = str(res.get("error") or "no video returned")
    stage2_label = (
        f"runpod_generate_chained_video (workflow {wf_name}, stage 2/2: chained Wan 2.2 segments)"
        if use_chained
        else f"runpod_generate_video (workflow {wf_name}, stage 2/2: Wan 2.2 image-to-video)"
    )
    _note_failure(ts, stage2_label, err)
    return f"Error: stage 2/2 (video from the newly generated image) failed: {err}", markers


def _as_float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


_NON_GENERATION_RE = re.compile(
    r"\b(?:nao\s+(?:gere|gera|gerar|faca|crie)|sem\s+gerar|como\s+(?:eu\s+)?(?:poderia|posso|devo)\s+pedir|"
    r"me\s+fala\s+como|qual\s+(?:o\s+)?status|status\s+do\s+pod|parar\s+o\s+pod|stop\s+pod|deslig\w*\s+o\s+pod|"
    r"listar\s+(?:modelos|loras|workflows)|quais\s+loras)\b",
    re.IGNORECASE,
)


def _should_fast_path_batch(message: str, *, attachments: list[str] | None = None) -> tuple[str, int] | None:
    """Detect multi-item image or video batch requests so we pipeline them directly without a monolithic LLM tool call."""
    from hermes_swarm.runpod_prompt import _strip_accents, requested_image_count, requested_video_count

    raw = (message or "").strip()
    if not raw:
        return None
    low = _strip_accents(raw.lower())
    if _NON_GENERATION_RE.search(low):
        return None
    v_count = requested_video_count(raw)
    if user_requests_video(raw) and v_count >= 2:
        return ("video", v_count)
    if not user_requests_video(raw):
        i_count = requested_image_count(raw)
        if i_count >= 2:
            return ("image", i_count)
    return None


def _free_pod_vram_for_planning(home: Path, agent: str, opener) -> bool:
    """Best-effort ComfyUI VRAM unload before Qwen plans prompts (never raises, never blocks the batch)."""
    try:
        from hermes_swarm.runpod_gen import free_comfyui_vram

        return bool(free_comfyui_vram(Path(home), agent, opener=opener))
    except Exception:
        return False


def _unload_obliterated_for_generation(home: Path, agent: str, opener) -> bool:
    """Best-effort Obliterated unload before ComfyUI generation (never raises, never blocks the job)."""
    try:
        from hermes_swarm.runpod_gen import unload_obliterated_vram

        return bool(unload_obliterated_vram(Path(home), agent, opener=opener))
    except Exception:
        return False


def _prepare_planning_gpu(home: Path | None, turn_state: dict | None, opener=None) -> bool:
    """Free ComfyUI VRAM before Obliterated plans or translates prompts."""
    if home is None:
        return False
    ts = turn_state if isinstance(turn_state, dict) else {}
    agent = str(ts.get("agent") or "runpod-expert")
    return _free_pod_vram_for_planning(Path(home), agent, opener if opener is not None else ts.get("opener"))


def _plan_all_prompt_chunks(
    home: Path,
    agent: str,
    *,
    user_msg: str,
    character: str,
    kind: str,
    n: int,
    step: int,
    tool_prompts: list[str] | None,
    history: list[dict] | None,
    llm_call,
    retry_delay: float,
    is_cancelled,
    announce,
    on_chunk,
) -> tuple[list[tuple[int, int, dict]], bool]:
    """Phase 1: craft EVERY prompt chunk with Qwen while ComfyUI models are unloaded (full VRAM for Qwen).

    announce(start, end) runs right BEFORE each chunk is crafted; on_chunk(cidx, start, chunk) right after.
    Returns ([(chunk_index, start_index, chunk_result), ...], cancelled).
    """
    from hermes_swarm.runpod_prompt import iter_prompt_chunks

    planned: list[tuple[int, int, dict]] = []
    chunks_total = (n + step - 1) // step
    gen = iter_prompt_chunks(
        user_msg,
        character=character,
        kind=kind,
        count=n,
        chunk_size=step,
        tool_prompts=tool_prompts,
        history=history,
        home=Path(home),
        llm_call=llm_call,
        retries=1,
        retry_delay=retry_delay,
        is_cancelled=is_cancelled,
    )
    # iter_prompt_chunks crafts lazily on each next(); announce the upcoming range first.
    for cidx in range(chunks_total):
        if callable(is_cancelled) and is_cancelled():
            return planned, True
        start = cidx * step
        announce(start, min(n, start + step))
        try:
            item = next(gen)
        except StopIteration:
            break
        planned.append(item)
        on_chunk(item[0], item[1], item[2])
    gen.close()
    if callable(is_cancelled) and is_cancelled():
        return planned, True
    return planned, False


def _run_pipelined_image_batch(
    home: Path,
    agent: str,
    turn_state: dict,
    *,
    count: int,
    character: str,
    opener,
    ref_path: str = "",
    skin_lora: str = "",
    visual_qa: bool = False,
    tool_prompts: list[str] | None = None,
    chunk_size: int = 0,
    retry_delay: float = 0.8,
) -> tuple[str, list[str]]:
    """Two phases: (1) plan ALL prompt chunks with Qwen while ComfyUI VRAM is freed,
    then (2) generate ALL images straight through on ComfyUI (single model load)."""
    from hermes_swarm.runpod_gen import (
        BatchCancelledError,
        emit_batch_progress,
        finalize_image_batch,
        generate_images,
        generate_reference_images,
        record_prompt_in_run_log,
    )
    from hermes_swarm.runpod_prompt import MAX_BATCH_COUNT, PROMPT_CHUNK_SIZE

    n = max(1, min(MAX_BATCH_COUNT, int(count or 1)))
    step = max(1, min(PROMPT_CHUNK_SIZE, int(chunk_size or PROMPT_CHUNK_SIZE)))
    is_cancelled = turn_state.get("is_cancelled") if isinstance(turn_state, dict) else None
    batch = uuid.uuid4().hex[:12]
    prefix = "RunPod PuLID" if ref_path else "RunPod"
    model_label = "FLUX PuLID (RunPod)" if ref_path else "Z-Image Turbo (RunPod)"
    short_model = model_label.replace(" (RunPod)", "")
    user_msg = str((turn_state or {}).get("user_message") or "").strip() or "\n".join(tool_prompts or [])
    history = turn_state.get("history") if isinstance(turn_state, dict) and isinstance(turn_state.get("history"), list) else None
    llm_call = turn_state.get("llm_call") if isinstance(turn_state, dict) else None

    def progress(label: str, status: str = "running", done: int = 0, new: bool = False) -> None:
        emit_batch_progress(
            Path(home), agent, label, status, stage="image", model=short_model, done=done, total=n, batch=batch, new=new
        )

    progress(f"{prefix}: planning batch 0/{n}...", new=True)

    all_paths: list[str] = []
    all_markers: list[str] = []
    stopped = False
    cancelled = False

    # ---- Phase 1: free ComfyUI VRAM, then plan ALL prompts with Qwen ----
    _free_pod_vram_for_planning(Path(home), agent, opener)

    def _announce(start: int, end: int) -> None:
        progress(f"{prefix}: planning prompts {start + 1}-{end}/{n}...")

    def _log_chunk(cidx: int, start: int, chunk: dict) -> None:
        try:
            prompts = [str(p).strip() for p in (chunk.get("image_prompts") or []) if str(p).strip()]
            end = min(n, start + len(prompts))
            log_lines = [f"Image prompt {start + i}: {p}" for i, p in enumerate(prompts, start=1)]
            record_prompt_in_run_log(
                Path(home),
                agent,
                f"Batch chunk {cidx + 1} ({start + 1}-{end}/{n}, {chunk.get('source') or 'llm'})",
                "\n".join(log_lines),
            )
        except Exception:
            pass

    planned_chunks: list[list[str]] = []
    if callable(is_cancelled) and is_cancelled():
        cancelled = True
    else:
        planned, cancelled = _plan_all_prompt_chunks(
            Path(home),
            agent,
            user_msg=user_msg,
            character=character,
            kind="image",
            n=n,
            step=step,
            tool_prompts=tool_prompts,
            history=history,
            llm_call=llm_call,
            retry_delay=retry_delay,
            is_cancelled=is_cancelled,
            announce=_announce,
            on_chunk=_log_chunk,
        )
        for _cidx, _start, chunk in planned:
            prompts = [str(p).strip() for p in (chunk.get("image_prompts") or []) if str(p).strip()]
            if prompts:
                planned_chunks.append(prompts)
    if cancelled:
        stopped = True

    # ---- Phase 2: unload Obliterated, then generate ALL planned images straight through on ComfyUI ----
    if not stopped:
        _unload_obliterated_for_generation(Path(home), agent, opener)
        for cidx, prompts in enumerate(planned_chunks):
            if callable(is_cancelled) and is_cancelled():
                stopped = True
                cancelled = True
                break
            try:
                if ref_path:
                    res = generate_reference_images(
                        Path(home),
                        agent,
                        ref_path,
                        prompts,
                        opener=opener,
                        skin_lora=skin_lora,
                        visual_qa=visual_qa,
                        batch_id=batch,
                        offset=len(all_paths),
                        total_count=n,
                        finalize_batch=False,
                        is_cancelled=is_cancelled,
                    )
                else:
                    res = generate_images(
                        Path(home),
                        agent,
                        prompts,
                        opener=opener,
                        lora_name=character or "greta",
                        skin_lora=skin_lora,
                        visual_qa=visual_qa,
                        batch_id=batch,
                        offset=len(all_paths),
                        total_count=n,
                        finalize_batch=False,
                        is_cancelled=is_cancelled,
                    )
            except BatchCancelledError:
                stopped = True
                cancelled = True
                break
            except Exception as exc:
                stopped = True
                _note_failure(turn_state, "runpod_generate_image", f"Batch chunk {cidx + 1} failed: {str(exc)[:180]}")
                break
            if res.get("model_label"):
                model_label = str(res["model_label"])
                short_model = model_label.replace(" (RunPod)", "")
            gen_paths = list(res.get("paths") or [])
            all_paths.extend(str(p) for p in gen_paths)
            text_chunk = str(res.get("text") or "")
            for m in re.findall(r"\[\[herdz-image:[^\]]+\]\]", text_chunk):
                if m not in all_markers:
                    all_markers.append(m)
            if isinstance(turn_state, dict) and gen_paths:
                turn_state["generated_image"] = str(gen_paths[-1])
                turn_state["image_failed"] = False
                turn_state["image_ok"] = True

    if callable(is_cancelled) and is_cancelled():
        stopped = True
        cancelled = True

    finalize_image_batch(
        Path(home),
        agent,
        batch=batch,
        done=len(all_paths),
        total=n,
        model_label=model_label,
        stopped=stopped,
        prefix=prefix,
    )
    if len(all_paths) > 1:
        zip_marker = f"[[herdz-zip:batch={batch}&agent={agent}]]"
        if zip_marker not in all_markers:
            all_markers.append(zip_marker)
    if isinstance(turn_state, dict) and not all_paths:
        turn_state["image_failed"] = True
        if not cancelled:
            _note_failure(turn_state, "runpod_generate_image", "No images were generated in batch.")

    if cancelled:
        summary = f"Batch stopped by operator ({len(all_paths)}/{n} images)."
    else:
        summary = f"{len(all_paths)} image." if len(all_paths) == 1 else f"{len(all_paths)} images."
    if all_markers:
        summary = summary + "\n" + "\n".join(all_markers)
    return summary, all_markers


def _run_pipelined_video_batch(
    home: Path,
    agent: str,
    turn_state: dict,
    *,
    count: int,
    character: str,
    opener,
    chunk_size: int = 0,
    retry_delay: float = 0.8,
) -> tuple[str, list[str]]:
    """Two phases: (1) plan ALL video prompt chunks with Qwen while ComfyUI VRAM is freed,
    then (2) generate ALL videos straight through on ComfyUI (Wan 2.2)."""
    from hermes_swarm.runpod_gen import (
        emit_batch_progress,
        generate_video_from_prompt,
        record_prompt_in_run_log,
    )
    from hermes_swarm.runpod_prompt import MAX_BATCH_COUNT, PROMPT_CHUNK_SIZE

    n = max(1, min(MAX_BATCH_COUNT, int(count or 1)))
    step = max(1, min(PROMPT_CHUNK_SIZE, int(chunk_size or PROMPT_CHUNK_SIZE)))
    is_cancelled = turn_state.get("is_cancelled") if isinstance(turn_state, dict) else None
    batch = uuid.uuid4().hex[:12]
    user_msg = str((turn_state or {}).get("user_message") or "").strip()
    history = turn_state.get("history") if isinstance(turn_state, dict) and isinstance(turn_state.get("history"), list) else None
    llm_call = turn_state.get("llm_call") if isinstance(turn_state, dict) else None
    dur = float((turn_state or {}).get("user_duration") or 0)
    if isinstance(turn_state, dict):
        turn_state["video_requested"] = True

    def progress(label: str, status: str = "running", done: int = 0, new: bool = False) -> None:
        emit_batch_progress(
            Path(home), agent, label, status, stage="video", model="Wan 2.2", done=done, total=n, batch=batch, new=new
        )

    progress(f"RunPod Wan 2.2: planning {n} videos...", new=True)

    all_markers: list[str] = []
    done_count = 0
    stopped = False
    cancelled = False

    # ---- Phase 1: free ComfyUI VRAM, then plan ALL video prompts with Qwen ----
    _free_pod_vram_for_planning(Path(home), agent, opener)

    def _announce(start: int, end: int) -> None:
        progress(f"RunPod Wan 2.2: planning prompts {start + 1}-{end}/{n}...")

    def _log_chunk(cidx: int, start: int, chunk: dict) -> None:
        try:
            pairs = list(chunk.get("video_prompts") or [])
            lines = [
                f"Video {start + i}: {p.get('image_prompt', '')} | motion: {p.get('motion_prompt', '')}"
                for i, p in enumerate(pairs, start=1)
            ]
            record_prompt_in_run_log(
                Path(home), agent, f"Video batch chunk {cidx + 1} ({start + 1}-{start + len(pairs)}/{n}, {chunk.get('source') or 'llm'})", "\n".join(lines)
            )
        except Exception:
            pass

    planned_pairs: list[dict] = []
    if callable(is_cancelled) and is_cancelled():
        cancelled = True
    else:
        planned, cancelled = _plan_all_prompt_chunks(
            Path(home),
            agent,
            user_msg=user_msg,
            character=character,
            kind="video",
            n=n,
            step=step,
            tool_prompts=None,
            history=history,
            llm_call=llm_call,
            retry_delay=retry_delay,
            is_cancelled=is_cancelled,
            announce=_announce,
            on_chunk=_log_chunk,
        )
        for _cidx, _start, chunk in planned:
            pairs = list(chunk.get("video_prompts") or [])
            if not pairs and chunk.get("image_prompt"):
                pairs = [{"image_prompt": chunk["image_prompt"], "motion_prompt": chunk.get("motion_prompt") or ""}]
            planned_pairs.extend(p for p in pairs if isinstance(p, dict))
    if cancelled:
        stopped = True

    # ---- Phase 2: unload Obliterated, then generate ALL planned videos straight through on ComfyUI ----
    if not stopped:
        _unload_obliterated_for_generation(Path(home), agent, opener)
        for pair in planned_pairs[:n]:
            if callable(is_cancelled) and is_cancelled():
                stopped = True
                cancelled = True
                break
            g_idx = done_count + 1
            progress(f"RunPod Wan 2.2: generating video {g_idx}/{n}...", done=done_count)
            try:
                res = generate_video_from_prompt(
                    Path(home),
                    agent,
                    str(pair.get("image_prompt") or ""),
                    str(pair.get("motion_prompt") or ""),
                    opener=opener,
                    lora_name=character or "greta",
                    duration_seconds=dur,
                )
            except Exception as exc:
                stopped = True
                _note_failure(turn_state, "runpod_generate_video", f"Video {g_idx}/{n} failed: {str(exc)[:180]}")
                break
            if res.get("ok"):
                done_count += 1
                if isinstance(turn_state, dict):
                    turn_state["video_ok"] = True
                for m in re.findall(r"\[\[herdz-video:[^\]]+\]\]", str(res.get("text") or "")):
                    if m not in all_markers:
                        all_markers.append(m)
            else:
                _note_failure(turn_state, "runpod_generate_video", str(res.get("error") or f"Video {g_idx}/{n} failed")[:180])
                stopped = True
                break

    if callable(is_cancelled) and is_cancelled():
        stopped = True
        cancelled = True

    progress(
        f"RunPod Wan 2.2: {'stopped at' if stopped else 'done'} {done_count}/{n}",
        "stopped" if stopped else "done",
        done=done_count,
    )
    summary = (
        f"Video batch stopped by operator ({done_count}/{n} videos)."
        if cancelled
        else (f"{done_count} video." if done_count == 1 else f"{done_count} videos.")
    )
    if all_markers:
        summary = summary + "\n" + "\n".join(all_markers)
    return summary, all_markers


def _execute_runpod_tool(home: Path, agent: str, name: str, args: dict, *, opener, turn_state: dict | None = None) -> tuple[str, list[str]]:
    """Run one RunPod tool call safely. Returns (result_text, media_markers)."""
    from hermes_swarm.lora_registry import load_loras
    from hermes_swarm.runpod_gen import (
        RunPodError,
        generate_images,
        generate_reference_images,
        SINGLE_VIDEO_MAX_SECONDS,
        CHAINED_VIDEO_DEFAULT_SECONDS,
        generate_chained_video,
        generate_video,
        list_comfy_workflows,
        pod_status,
        save_comfy_workflow,
        start_pod,
        stop_pod,
    )

    markers: list[str] = []
    if isinstance(turn_state, dict) and opener is not None:
        turn_state.setdefault("opener", opener)
        turn_state.setdefault("agent", agent)
    try:
        if name == "runpod_status":
            row = pod_status(home, agent, opener=opener)
            return json.dumps(row, ensure_ascii=False), markers
        if name == "runpod_list_models":
            loras = load_loras(home)
            return json.dumps(
                {
                    "loras": [{"id": x.get("id"), "name": x.get("name"), "base": x.get("base"), "trigger": x.get("trigger")} for x in loras],
                    "reference_mode": "Flux.1 Dev FP8 + PuLID v0.9.0 (pass reference_image_path, optional flux skin_lora='amateurphoto-v6-forcu.safetensors')",
                },
                ensure_ascii=False,
            ), markers
        if name == "runpod_generate_image":
            from hermes_swarm.runpod_prompt import MAX_BATCH_COUNT, PROMPT_CHUNK_SIZE, requested_image_count, requests_multiple_images

            raw_prompts = args.get("prompts") or []
            if isinstance(raw_prompts, str):
                raw_prompts = [raw_prompts]
            prompts = [str(p).strip() for p in raw_prompts if str(p).strip()][:MAX_BATCH_COUNT]
            if not prompts:
                return "Error: at least one prompt is required.", markers
            ref_path = str(args.get("reference_image_path") or "").strip()
            skin_lora = str(args.get("skin_lora") or "").strip()
            vqa = bool(args.get("visual_qa", True))
            is_cancelled = turn_state.get("is_cancelled") if isinstance(turn_state, dict) else None
            target_count = len(prompts)
            img_char = str(args.get("lora_name") or "").strip()
            if isinstance(turn_state, dict) and str(turn_state.get("user_message") or "").strip():
                img_char = img_char or character_for_request(
                    str(turn_state.get("user_message") or ""), turn_state.get("history")
                )
                want = requested_image_count(str(turn_state.get("user_message") or ""))
                target_count = want or (
                    len(prompts)
                    if len(prompts) > 1 and requests_multiple_images(str(turn_state.get("user_message") or ""))
                    else 1
                )
                if target_count > PROMPT_CHUNK_SIZE:
                    summary, batch_markers = _run_pipelined_image_batch(
                        Path(home),
                        agent,
                        turn_state,
                        count=target_count,
                        character=img_char or "greta",
                        opener=opener,
                        ref_path=ref_path,
                        skin_lora=skin_lora,
                        visual_qa=vqa,
                        tool_prompts=prompts,
                    )
                    markers.extend(batch_markers)
                    return summary, markers
                crafted = _craft_for_turn(
                    turn_state, kind="image", tool_prompts=prompts, character=img_char, home=Path(home),
                    count=target_count,
                )
                crafted_rows = [str(p).strip() for p in (crafted.get("image_prompts") or []) if str(p).strip()]
                if crafted_rows:
                    prompts = crafted_rows
            user_msg = str(turn_state.get("user_message") or "") if isinstance(turn_state, dict) else ""
            attached = [str(x) for x in ((turn_state or {}).get("attachments") or [])] if isinstance(turn_state, dict) else []
            engine = str(args.get("engine") or "").strip().lower()
            qwen_mode = str(args.get("mode") or "").strip().lower()
            if not ref_path and attached and (engine == "qwen" or qwen_edit_request(user_msg)):
                ref_path = attached[0]
            if ref_path and (engine == "qwen" or (engine != "pulid" and qwen_edit_request(user_msg))):
                if qwen_mode not in {"fast", "quality"}:
                    qwen_mode = qwen_edit_request(user_msg) or "fast"
                llm_call = turn_state.get("llm_call") if isinstance(turn_state, dict) else None
                if callable(llm_call):
                    _prepare_planning_gpu(Path(home), turn_state if isinstance(turn_state, dict) else None, opener)
                text, qmarkers = _run_qwen_edit(Path(home), agent, ref_path, vary_qwen_prompts(prompts, llm_call), qwen_mode, turn_state, opener)
                markers.extend(qmarkers)
                if qmarkers:
                    _remember_saved_ref(Path(home), agent, ref_path, str((turn_state or {}).get("conversation") or "") if isinstance(turn_state, dict) else "", turn_state)
                return text, markers
            if ref_path:
                res = generate_reference_images(
                    home,
                    agent,
                    _host_path(Path(home), ref_path),
                    prompts,
                    opener=opener,
                    skin_lora=skin_lora,
                    visual_qa=vqa,
                    is_cancelled=is_cancelled,
                )
            else:
                lora_name = str(args.get("lora_name") or img_char or "greta").strip()
                res = generate_images(
                    home,
                    agent,
                    prompts,
                    opener=opener,
                    lora_name=lora_name,
                    skin_lora=skin_lora,
                    visual_qa=vqa,
                    is_cancelled=is_cancelled,
                )
            gen_paths = res.get("paths") or []
            if isinstance(turn_state, dict):
                if gen_paths:
                    turn_state["generated_image"] = str(gen_paths[-1])
                    turn_state["image_failed"] = False
                    turn_state["image_ok"] = True
                else:
                    turn_state["image_failed"] = True
                    _note_failure(turn_state, "runpod_generate_image", str(res.get("text") or "no image returned")[:300])
            text = str(res.get("text") or "")
            markers.extend(re.findall(r"\[\[herdz-(?:image|video|zip):[^\]]+\]\]", text))
            return text or f"Generated {len(gen_paths)} image(s).", markers
        if name == "runpod_generate_video":
            if isinstance(turn_state, dict):
                turn_state["video_requested"] = True
            img = str(args.get("image_path") or "latest").strip()
            gen_img = str(turn_state.get("generated_image") or "") if isinstance(turn_state, dict) else ""
            allow_existing = bool(turn_state.get("allow_existing_image")) if isinstance(turn_state, dict) else False
            attached = [str(x) for x in ((turn_state or {}).get("attachments") or [])] if isinstance(turn_state, dict) else []
            if img.lower() == "latest" or not img:
                if gen_img:
                    img = gen_img
                elif isinstance(turn_state, dict) and turn_state.get("image_failed"):
                    msg = "Error: source image generation failed in this turn; video generation aborted instead of animating an unrelated older image."
                    _note_failure(turn_state, "runpod_generate_video", msg)
                    return msg, markers
                elif allow_existing:
                    img = (attached[0] if attached and Path(attached[0]).is_file() else "") or _latest_runpod_image(home)
                elif isinstance(turn_state, dict):
                    return _run_prompt_to_video(home, agent, turn_state, opener=opener, motion_prompt=str(args.get("prompt") or ""), duration_seconds=_as_float(args.get("duration_seconds")))
                else:
                    msg = ("Error: no new source image was generated in this turn, and the user did not ask to animate an existing image. "
                           "Video generation aborted instead of animating an unrelated older image.")
                    return msg, markers
            else:
                from_this_turn = _same_file(img, gen_img)
                from_attachment = any(_same_file(img, a) or Path(a).name == Path(img).name for a in attached)
                if not from_this_turn and not allow_existing and not from_attachment:
                    if gen_img:
                        img = gen_img
                    elif isinstance(turn_state, dict) and turn_state.get("image_failed"):
                        msg = (f"Error: image_path '{Path(img).name}' was not generated in this turn and source image generation failed in this turn. "
                               "Video generation aborted instead of animating an unrelated older image.")
                        _note_failure(turn_state, "runpod_generate_video", msg)
                        return msg, markers
                    elif isinstance(turn_state, dict):
                        return _run_prompt_to_video(home, agent, turn_state, opener=opener, motion_prompt=str(args.get("prompt") or ""), duration_seconds=_as_float(args.get("duration_seconds")))
                    else:
                        msg = (f"Error: image_path '{Path(img).name}' was not generated in this turn and the user did not ask to animate an existing image. "
                               "Video generation aborted instead of animating an unrelated older image.")
                        return msg, markers
            if not img:
                msg = "Error: no source image found for video generation."
                _note_failure(turn_state, "runpod_generate_video", msg)
                return msg, markers
            prompt = str(args.get("prompt") or "subtle natural movement, cinematic lighting").strip()
            if isinstance(turn_state, dict) and str(turn_state.get("user_message") or "").strip() and (
                looks_bad(prompt) or prompt.strip() == str(turn_state.get("user_message") or "").strip()
            ):
                vid_char = character_for_request(str(turn_state.get("user_message") or ""), turn_state.get("history"))
                crafted = _craft_for_turn(turn_state, kind="video", tool_prompts=[prompt], character=vid_char, home=Path(home))
                prompt = str(crafted.get("motion_prompt") or prompt).strip() or prompt
            dur = args.get("duration_seconds") or 0
            try:
                dur = float(dur)
            except (TypeError, ValueError):
                dur = 0
            user_dur = float((turn_state or {}).get("user_duration") or 0) if isinstance(turn_state, dict) else 0.0
            if user_dur > 0:
                dur = user_dur
            want_chain = bool(dur > SINGLE_VIDEO_MAX_SECONDS or (isinstance(turn_state, dict) and turn_state.get("user_wants_chained")))
            if want_chain:
                chain_dur = dur if dur > SINGLE_VIDEO_MAX_SECONDS else CHAINED_VIDEO_DEFAULT_SECONDS
                res = generate_chained_video(home, agent, img, prompt, opener=opener, duration_seconds=chain_dur)
            else:
                res = generate_video(home, agent, img, prompt, opener=opener, duration_seconds=dur)
            text = str(res.get("text") or "")
            found = re.findall(r"\[\[herdz-(?:image|video|zip):[^\]]+\]\]", text)
            markers.extend(found)
            if isinstance(turn_state, dict):
                if any("herdz-video" in m for m in found):
                    turn_state["video_ok"] = True
                else:
                    _note_failure(turn_state, "runpod_generate_video", text[:300] or "no video returned")
            return text or "Generated 1 video.", markers
        if name == "runpod_generate_video_from_prompt":
            ts = turn_state if isinstance(turn_state, dict) else None
            if ts is not None and ts.get("generated_image") and not ts.get("image_failed"):
                ts["video_requested"] = True
                sub = {"image_path": ts["generated_image"], "prompt": args.get("prompt"), "duration_seconds": args.get("duration_seconds")}
                return _execute_runpod_tool(home, agent, "runpod_generate_video", sub, opener=opener, turn_state=ts)
            if ts is not None and ts.get("allow_existing_image"):
                ts["video_requested"] = True
                sub = {"image_path": "latest", "prompt": args.get("prompt"), "duration_seconds": args.get("duration_seconds")}
                return _execute_runpod_tool(home, agent, "runpod_generate_video", sub, opener=opener, turn_state=ts)
            motion = str(args.get("prompt") or "").strip()
            if ts is None:
                ts = {"user_message": motion}
            return _run_prompt_to_video(home, agent, ts, opener=opener, motion_prompt=motion, duration_seconds=_as_float(args.get("duration_seconds")), lora_hint=str(args.get("lora_name") or ""), reference_image_path=str(args.get("reference_image_path") or ""))
        if name == "runpod_generate_chained_video":
            ts = turn_state if isinstance(turn_state, dict) else {}
            ts["video_requested"] = True
            ts["user_wants_chained"] = True
            raw_segs = args.get("segment_prompts") or []
            if isinstance(raw_segs, str):
                raw_segs = [raw_segs]
            seg_prompts = [str(p).strip() for p in raw_segs if str(p).strip()][:20]
            motion = str(args.get("prompt") or (seg_prompts[0] if seg_prompts else "")).strip()
            dur = float(ts.get("user_duration") or 0) or _as_float(args.get("duration_seconds"))
            if dur <= SINGLE_VIDEO_MAX_SECONDS:
                dur = CHAINED_VIDEO_DEFAULT_SECONDS
            img_arg = str(args.get("image_path") or "").strip()
            gen_img = str(ts.get("generated_image") or "")
            allow_existing = bool(ts.get("allow_existing_image"))
            attached = [str(x) for x in (ts.get("attachments") or [])]
            chosen_img = ""
            if gen_img and not ts.get("image_failed"):
                chosen_img = gen_img
            elif allow_existing:
                if img_arg and img_arg.lower() != "latest" and Path(img_arg).is_file():
                    chosen_img = img_arg
                elif attached and Path(attached[0]).is_file():
                    chosen_img = attached[0]
                else:
                    chosen_img = _latest_runpod_image(home)
            if chosen_img:
                res = generate_chained_video(
                    home,
                    agent,
                    chosen_img,
                    _english_motion(ts, motion, home) or "subtle natural movement, cinematic lighting",
                    opener=opener,
                    duration_seconds=dur,
                    segment_prompts=seg_prompts or None,
                )
                text = str(res.get("text") or "")
                found = re.findall(r"\[\[herdz-(?:image|video|zip):[^\]]+\]\]", text)
                markers.extend(found)
                if any("herdz-video" in m for m in found):
                    ts["video_ok"] = True
                else:
                    _note_failure(ts, "runpod_generate_chained_video", text[:300] or "no video returned")
                return text or "Generated 1 chained video.", markers
            if "user_message" not in ts:
                ts["user_message"] = motion
            return _run_prompt_to_video(
                home,
                agent,
                ts,
                opener=opener,
                motion_prompt=motion,
                duration_seconds=dur,
                lora_hint=str(args.get("lora_name") or ""),
                chained=True,
                segment_prompts=seg_prompts or None,
                reference_image_path=str(args.get("reference_image_path") or ""),
            )
        if name == "runpod_list_workflows":
            wfs = list_comfy_workflows(home, agent, opener=opener)
            return json.dumps({"workflows": wfs}, ensure_ascii=False), markers
        if name == "runpod_save_workflow":
            wf_name = str(args.get("name") or "").strip()
            wf_obj = args.get("workflow")
            if isinstance(wf_obj, str):
                try:
                    wf_obj = json.loads(wf_obj)
                except json.JSONDecodeError:
                    return "Error: workflow must be a valid JSON object.", markers
            saved = save_comfy_workflow(home, agent, wf_name, wf_obj, opener=opener)
            return json.dumps(saved, ensure_ascii=False), markers
        if name == "runpod_pod_control":
            action = str(args.get("action") or "").strip().lower()
            if action == "start":
                row = start_pod(home, agent, opener=opener, confirm=True)
                return json.dumps(row, ensure_ascii=False), markers
            if action == "stop":
                row = stop_pod(home, agent, opener=opener)
                return json.dumps(row, ensure_ascii=False), markers
            return "Error: action must be start or stop.", markers
        return f"Unknown tool: {name}", markers
    except RunPodError as exc:
        if name == "runpod_generate_image" and isinstance(turn_state, dict):
            turn_state["image_failed"] = True
        if name in {"runpod_generate_image", "runpod_generate_video", "runpod_generate_video_from_prompt", "runpod_generate_chained_video"}:
            _note_failure(turn_state, name, f"RunPod error: {exc}")
        return f"RunPod error: {exc}", markers
    except Exception as exc:
        if name == "runpod_generate_image" and isinstance(turn_state, dict):
            turn_state["image_failed"] = True
        if name in {"runpod_generate_image", "runpod_generate_video", "runpod_generate_video_from_prompt", "runpod_generate_chained_video"}:
            _note_failure(turn_state, name, f"Tool execution failed: {str(exc)[:180]}")
        return f"Tool execution failed: {str(exc)[:180]}", markers


def _post_chat(url: str, body: dict, *, opener, secret: str) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    request = Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with opener(request, timeout=180) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except Exception as exc:
        text = str(exc)
        if secret:
            text = text.replace(secret, "")
        raise ValueError(text.strip() or "RunPod chat request failed") from None


def _finish_turn(home, agent: str, text: str, turn_state: dict, markers: list[str], *, opener, use_tools: bool) -> str:
    """If the user asked for a video and the model never delivered one (no video tool call), run the right workflow in code."""
    if (
        use_tools and home is not None
        and turn_state.get("user_wants_video")
        and not turn_state.get("video_ok")
        and not turn_state.get("failures")
        and not turn_state.get("video_requested")
    ):
        if turn_state.get("generated_image") and not turn_state.get("image_failed"):
            _t, res_markers = _execute_runpod_tool(Path(home), agent, "runpod_generate_video", {"image_path": turn_state["generated_image"], "prompt": ""}, opener=opener, turn_state=turn_state)
        elif turn_state.get("allow_existing_image"):
            _t, res_markers = _execute_runpod_tool(Path(home), agent, "runpod_generate_video", {"image_path": "latest", "prompt": ""}, opener=opener, turn_state=turn_state)
        else:
            _t, res_markers = _run_prompt_to_video(Path(home), agent, turn_state, opener=opener)
        markers.extend(m for m in res_markers if m not in markers)
    missing = [m for m in dict.fromkeys(markers) if m not in text]
    if missing:
        text = (text + "\n\n" + "\n".join(missing)).strip()
    text = drop_saved_media_copies(home, agent, text)
    return finalize_runpod_reply(text, turn_state, markers)


_MEDIA_MARKER_RE = re.compile(
    r"\[\[(herdz-image|herdz-video|herdz-zip):([^\]]+)\]\]"
    r"|!?\[[^\]\n]*\]\((herdz-image|herdz-video):([^)\s]+)\)"
)


def _marker_parts(m: "re.Match[str]") -> tuple[str, str]:
    if m.group(1) is not None:
        return m.group(1), m.group(2).strip()
    return m.group(3), m.group(4).strip()


def drop_saved_media_copies(home, agent: str, text: str) -> str:
    """Remove media/zip markers from the final reply when the same media was already saved as a live card.

    Keeps exactly one stored copy of each image/video, so deleting that card never reveals a duplicate.
    """
    if not text or "[[herdz-" not in text or home is None:
        return text
    saved_paths, saved_zips = _live_note_media(home, agent)
    if not saved_paths and not saved_zips:
        return text

    def repl(m: re.Match) -> str:
        kind, arg = _marker_parts(m)
        if kind == "herdz-zip":
            b = re.search(r"batch=([A-Za-z0-9_-]+)", arg)
            return "" if b and b.group(1) in saved_zips else m.group(0)
        return "" if arg in saved_paths else m.group(0)

    out = _MEDIA_MARKER_RE.sub(repl, text)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def _live_note_media(home, agent: str) -> tuple[set[str], set[str]]:
    paths: set[str] = set()
    zips: set[str] = set()
    try:
        import sqlite3
        from hermes_swarm.bot_agents import Agent, load_store
        from hermes_swarm.hermes_transcript import db_for_profile, resolve_chat_target

        store = Path(home) / "swarm-bot" / "agents.json"
        found = load_store(store).get(agent) if store.is_file() else None
        record = found or Agent(id=agent, name=agent, description="", instructions="")
        profile, session_id = resolve_chat_target(home, record)
        db = Path(db_for_profile(home, profile))
        if not db.is_file():
            return paths, zips
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as con:
            cols = {r[1] for r in con.execute("pragma table_info(messages)")}
            if "platform_message_id" not in cols:
                return paths, zips
            active = "and ifnull(active, 1) = 1" if "active" in cols else ""
            rows = con.execute(
                "select content from messages where session_id = ? and role = 'assistant' and platform_message_id like 'runpod:%' "
                f"{active} order by id desc limit 500",
                (session_id,),
            ).fetchall()
        for (content,) in rows:
            for _m in _MEDIA_MARKER_RE.finditer(str(content or "")):
                kind, arg = _marker_parts(_m)
                if kind == "herdz-zip":
                    b = re.search(r"batch=([A-Za-z0-9_-]+)", arg)
                    if b:
                        saved = b.group(1)
                        zips.add(saved)
                else:
                    paths.add(arg.strip())
    except Exception:
        pass
    return paths, zips


def complete_chat(
    base_url: str,
    model: str,
    message: str,
    *,
    opener,
    api_key: str = "",
    home: Path | None = None,
    agent: str = "runpod-expert",
    history: list[dict] | None = None,
    attachments: list[str] | None = None,
    enable_tools: bool | None = None,
    is_cancelled=None,
    saved_ref: str = "",
    conversation: str = "",
) -> str:
    """OpenAI-compatible chat call with optional history and RunPod tool-calling loop."""
    if _is_obliterated(home, model):
        base_url = discover_obliterated_base_url(home, base_url, opener=opener, agent=agent)
    url = chat_url(base_url)
    secret = (api_key or os.environ.get("RUNPOD_CHAT_API_KEY") or "").strip()
    llm_call = _llm_crafter(url, model, secret, opener)
    use_tools = bool(home is not None) if enable_tools is None else bool(enable_tools and home is not None)

    messages: list[dict] = [{"role": "system", "content": OBLITERATED_SYSTEM_PROMPT + QWEN_EDIT_SYSTEM_NOTE}]
    if history:
        for turn in history[-8:]:
            role = str(turn.get("role") or "")
            content = str(turn.get("content") or "").strip()
            if role in {"user", "assistant"} and content:
                messages.append({"role": role, "content": content[:2000]})
    user_content = message
    if attachments:
        paths_note = "\n".join(f"- {p}" for p in attachments[:6])
        user_content = f"{message}\n\n[Attached files on server — usable as reference_image_path or image_path]:\n{paths_note}"
    messages.append({"role": "user", "content": user_content})

    collected_markers: list[str] = []
    turn_state: dict = {
        "generated_image": "",
        "image_failed": False,
        "failures": [],
        "user_duration": duration_from_user_text(message),
        "allow_existing_image": user_allows_existing_image(message, attachments),
        "attachments": list(attachments or []),
        "user_message": message,
        "history": list(history or []),
        "llm_call": llm_call,
        "agent": agent,
        "user_wants_video": user_requests_video(message) or user_requests_chained_video(message),
        "user_wants_chained": user_requests_chained_video(message) or (duration_from_user_text(message) > 6.0),
        "is_cancelled": is_cancelled,
        "conversation": conversation,
        "obliterated": _is_obliterated(home, model),
        "chat_model": model,
        "opener": opener,
    }
    if not turn_state["attachments"] and home is not None:
        turn_state["attachments"] = _image_attachments(Path(home), message)
    if turn_state["attachments"]:
        turn_state["allow_existing_image"] = True
    ref_selected = False
    ref_resolved = False
    if home is not None and _saved_refs_enabled(agent):
        resolved = _resolve_saved_ref(
            Path(home), agent, message, conversation=conversation, saved_ref=saved_ref,
            has_attachments=bool(turn_state["attachments"]),
        )
        if resolved.get("error"):
            return _finish_turn(home, agent, str(resolved["error"]), turn_state, collected_markers, opener=opener, use_tools=use_tools)
        if resolved.get("path"):
            turn_state["attachments"] = [str(resolved["path"])] + [a for a in turn_state["attachments"] if str(a) != str(resolved["path"])]
            turn_state["allow_existing_image"] = True
            turn_state["saved_ref_label"] = str(resolved.get("label") or "")
            turn_state["saved_ref_id"] = str(resolved.get("id") or "")
            ref_selected = resolved.get("source") == "selected"
            ref_resolved = True
            cleaned = _strip_saved_ref_phrases(message)
            if cleaned:
                turn_state["user_message"] = cleaned
            label = str(resolved.get("label") or "") or "last used"
            messages[-1]["content"] = (
                messages[-1]["content"] + "\n\n[Saved reference photo on server — usable as reference_image_path]:\n"
                + f"- {resolved['path']} (ref: {label})"
            )
    if use_tools and home is not None:
        qwen_mode = ""
        if not turn_state.get("user_wants_video") and turn_state["attachments"]:
            qwen_mode = qwen_edit_request(message)
            explicit_lora = bool(_LORA_WORD_RE.search(message or "")) and not (ref_selected or ref_resolved)
            if not qwen_mode and (ref_selected or ref_resolved or turn_state["attachments"]) and not explicit_lora:
                # A saved ref picked in the composer (Refs / Use ref) always wins: Qwen-Image-Edit with THAT photo,
                # even if the text says "lora" or never names the ref.
                # A saved ref picked in the composer, or named / "same photo" in chat, means reference-photo generation.
                qwen_mode = "quality" if _QWEN_QUALITY_RE.search(message or "") else "fast"
        if qwen_mode:
            try:
                from hermes_swarm.runpod_prompt import requested_image_count

                want = int(requested_image_count(message) or 1)
            except Exception:
                want = 1
            want = max(1, min(want, 30))
            if callable(llm_call):
                _prepare_planning_gpu(Path(home), turn_state, opener)
            summary, qwen_markers = _run_qwen_edit(
                Path(home), agent, str(turn_state["attachments"][0]), _qwen_edit_prompts(str(turn_state.get("user_message") or message), want, llm_call), qwen_mode, turn_state, opener,
            )
            collected_markers.extend(qwen_markers)
            if qwen_markers:
                _remember_saved_ref(Path(home), agent, str(turn_state["attachments"][0]), conversation, turn_state)
            return _finish_turn(home, agent, summary, turn_state, collected_markers, opener=opener, use_tools=use_tools)
        fast = _should_fast_path_batch(message, attachments=turn_state["attachments"])
        if fast is not None:
            fast_kind, fast_count = fast
            fast_char = character_for_request(message, history)
            if fast_kind == "image":
                ref_img = str(turn_state["attachments"][0]) if turn_state["attachments"] else ""
                _summary, batch_markers = _run_pipelined_image_batch(
                    Path(home),
                    agent,
                    turn_state,
                    count=fast_count,
                    character=fast_char or "greta",
                    opener=opener,
                    ref_path=ref_img,
                    visual_qa=bool(ref_img),
                )
                reply_text = _summary if (callable(is_cancelled) and is_cancelled()) else ""
                return _finish_turn(home, agent, reply_text, turn_state, batch_markers, opener=opener, use_tools=use_tools)
            if fast_kind == "video":
                _summary, batch_markers = _run_pipelined_video_batch(
                    Path(home),
                    agent,
                    turn_state,
                    count=fast_count,
                    character=fast_char or "greta",
                    opener=opener,
                )
                reply_text = _summary if (callable(is_cancelled) and is_cancelled()) else ""
                return _finish_turn(home, agent, reply_text, turn_state, batch_markers, opener=opener, use_tools=use_tools)
    max_rounds = 3 if use_tools else 1
    for _round in range(max_rounds):
        if home is not None:
            # ComfyUI may still hold the shared GPU from the previous job or tool round.
            _free_pod_vram_for_planning(Path(home), agent, opener)
        body: dict = {"model": model, "messages": messages}
        if use_tools:
            body["tools"] = RUNPOD_TOOLS
            body["tool_choice"] = "auto"
        payload = _post_chat(url, body, opener=opener, secret=secret)
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices:
            raise ValueError("RunPod chat returned an empty reply")
        msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
        tool_calls = msg.get("tool_calls") if isinstance(msg, dict) else None
        if use_tools and isinstance(tool_calls, list) and tool_calls and home is not None:
            messages.append(
                {
                    "role": "assistant",
                    "content": str(msg.get("content") or ""),
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls[:4]:
                fn = tc.get("function") if isinstance(tc, dict) else {}
                fn_name = str((fn or {}).get("name") or "")
                raw_args = (fn or {}).get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args if isinstance(raw_args, dict) else {})
                except json.JSONDecodeError:
                    parsed_args = {}
                result_text, markers = _execute_runpod_tool(Path(home), agent, fn_name, parsed_args, opener=opener, turn_state=turn_state)
                collected_markers.extend(markers)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or f"call_{fn_name}"),
                        "name": fn_name,
                        "content": result_text[:4000],
                    }
                )
            continue
        text = str((msg or {}).get("content") or "").strip()
        if collected_markers:
            missing = [m for m in dict.fromkeys(collected_markers) if m not in text]
            if missing:
                text = (text + "\n\n" + "\n".join(missing)).strip()
        if text or collected_markers or turn_state.get("user_wants_video"):
            return _finish_turn(home, agent, text, turn_state, collected_markers, opener=opener, use_tools=use_tools)
        raise ValueError("RunPod chat returned an empty reply")
    if collected_markers or turn_state.get("user_wants_video"):
        return _finish_turn(home, agent, "", turn_state, collected_markers, opener=opener, use_tools=use_tools)
    raise ValueError("RunPod chat returned an empty reply")
