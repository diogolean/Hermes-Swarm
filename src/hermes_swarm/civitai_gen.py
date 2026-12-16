"""Civitai text-to-image jobs.

``text_to_image_request`` is the only place the orchestration URL and JSON
body are built. A later live request can replace that function without
touching submit, poll, or download.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

# Private LoRA "Nerd Greta" (model 3069343, version 3495582). The AIR
# ecosystem is flux1, so the default checkpoint is a FLUX.1 checkpoint.
# Override with the model argument or CIVITAI_BASE_MODEL.
GRETA_LORA_AIR = "urn:air:flux1:lora:civitai:3069343@3495582"
DEFAULT_BASE_AIR = "urn:air:flux1:checkpoint:civitai:618692@691639"
ORCHESTRATION = "https://orchestration.civitai.com"
KEY_NAME = "CIVITAI_API_KEY"


class CivitaiError(ValueError):
    """A public Civitai failure. The message never includes the API key."""


def text_to_image_request(
    *,
    prompt: str,
    negative_prompt: str = "",
    width: int = 1024,
    height: int = 1024,
    steps: int = 28,
    cfg: float = 3.5,
    seed: int | None = None,
    quantity: int = 1,
    model: str = "",
    lora: str = GRETA_LORA_AIR,
    lora_strength: float = 0.8,
    trigger_word: str = "",
    nsfw: bool = False,
) -> tuple[str, dict]:
    """Return the submit URL and the workflow body."""
    count = max(1, min(4, int(quantity or 1)))
    hide = "false" if nsfw else "true"
    url = f"{ORCHESTRATION}/v2/consumer/workflows?whatif=false&wait=60&hideMatureContent={hide}"
    step_input: dict = {
        "prompt": prompt,
        "negativePrompt": negative_prompt or "",
        "model": (model or os.environ.get("CIVITAI_BASE_MODEL") or DEFAULT_BASE_AIR).strip(),
        "width": int(width),
        "height": int(height),
        "steps": int(steps),
        "cfgScale": float(cfg),
        "quantity": count,
    }
    if seed is not None and str(seed) != "":
        step_input["seed"] = int(seed)
    if lora:
        entry: dict = {"strength": float(lora_strength)}
        word = (trigger_word or os.environ.get("CIVITAI_LORA_TRIGGER") or "").strip()
        if word:
            entry["triggerWord"] = word
        step_input["additionalNetworks"] = {lora: entry}
    body = {
        "steps": [
            {
                "$type": "textToImage",
                "name": "step_0",
                "timeout": "00:05:00",
                "input": step_input,
            }
        ]
    }
    return url, body


def public_error(status: int, text: str) -> str:
    low = (text or "").lower()
    if status == 402 or ("buzz" in low and any(word in low for word in ("insufficient", "not enough", "balance", "payment"))):
        return "Civitai refused the job: not enough Buzz."
    if any(word in low for word in ("moderat", "blocked", "policy", "tos violation", "disallowed")):
        return "Civitai blocked this prompt (moderation)."
    return "Civitai image job failed."


def buzz_cost(payload: object) -> str:
    found = _find_buzz(payload)
    return "" if found is None else str(found)


def generate(
    home: Path,
    prompt: str,
    *,
    opener,
    negative_prompt: str = "",
    width: int = 1024,
    height: int = 1024,
    steps: int = 28,
    cfg: float = 3.5,
    seed: int | None = None,
    quantity: int = 1,
    model: str = "",
    lora: str = GRETA_LORA_AIR,
    lora_strength: float = 0.8,
    trigger_word: str = "",
    nsfw: bool = False,
    agent: str = "civitai-expert",
    timeout: float = 180,
    interval: float = 3,
    sleeper=time.sleep,
    today: str = "",
) -> dict:
    key = os.environ.get(KEY_NAME, "").strip()
    if not key:
        raise CivitaiError("Civitai is not connected.")
    text = (prompt or "").strip()
    if not text:
        raise CivitaiError("A prompt is required.")
    url, body = text_to_image_request(
        prompt=text,
        negative_prompt=negative_prompt,
        width=width,
        height=height,
        steps=steps,
        cfg=cfg,
        seed=seed,
        quantity=quantity,
        model=model,
        lora=lora,
        lora_strength=lora_strength,
        trigger_word=trigger_word,
        nsfw=nsfw,
    )
    submitted = _request_json(opener, url, key, body, timeout=60)
    cost = _note_buzz(submitted)
    job_id = str(submitted.get("id") or submitted.get("workflowId") or submitted.get("token") or "")
    payload = submitted
    if not _done(payload):
        if not job_id:
            raise CivitaiError("Civitai image job failed.")
        payload = _poll(opener, job_id, key, timeout=timeout, interval=interval, sleeper=sleeper)
        cost = _note_buzz(payload) or cost
    urls = _blob_urls(payload)
    if not urls:
        raise CivitaiError("Civitai returned no image.")
    stamp = today or date.today().isoformat()
    folder = Path(home) / "media" / "civitai" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    library = Path(home) / "attachments" / f"generated-{agent}" / stamp
    library.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    markers: list[str] = []
    for image_url in urls[:4]:
        data, suffix = _download(opener, image_url, key)
        name = f"{uuid.uuid4().hex[:12]}{suffix}"
        target = folder / name
        target.write_bytes(data)
        _own(target)
        copy = library / name
        copy.write_bytes(data)
        _own(copy)
        paths.append(str(target))
        markers.append(f"[[civitai-image:{stamp}/{name}]]")
    lines = ["Saved the image." if len(paths) == 1 else f"Saved {len(paths)} images."]
    lines.extend(f"/opt/data/media/civitai/{stamp}/{Path(path).name}" for path in paths)
    lines.extend(markers)
    if cost:
        lines.append(f"Buzz cost: {cost}")
    return {"paths": paths, "markers": markers, "buzz": cost, "text": "\n".join(lines)}


def resolve_image(home: Path, name: str) -> Path:
    relative = (name or "").strip().lstrip("/")
    if not relative or ".." in Path(relative).parts or len(Path(relative).parts) != 2:
        raise CivitaiError("image not found")
    day, filename = Path(relative).parts
    if len(day) != 10 or day[4] != "-" or day[7] != "-" or not day.replace("-", "").isdigit():
        raise CivitaiError("image not found")
    if not filename or "/" in filename or not all(ch.isalnum() or ch in "._-" for ch in filename):
        raise CivitaiError("image not found")
    root = (Path(home) / "media" / "civitai").resolve()
    target = (root / day / filename).resolve()
    if root not in target.parents or not target.is_file():
        raise CivitaiError("image not found")
    return target


def send_photos(token: str, chat_id: str, thread_id: str, paths: list[str], *, opener) -> None:
    """Post saved images into a forum topic. The bot token is not logged."""
    if not token or not chat_id or not str(thread_id).isdigit():
        return
    for path in paths:
        file = Path(path)
        if not file.is_file():
            continue
        _send_photo(token, chat_id, str(thread_id), file, opener)


def _poll(opener, job_id: str, key: str, *, timeout: float, interval: float, sleeper) -> dict:
    deadline = time.monotonic() + timeout
    url = f"{ORCHESTRATION}/v2/consumer/workflows/{job_id}"
    last = {}
    while True:
        last = _request_json(opener, url, key, None, timeout=30)
        _note_buzz(last)
        if _done(last):
            return last
        if _failed(last):
            raise CivitaiError(public_error(0, json.dumps(last)[:400]))
        if time.monotonic() >= deadline:
            raise CivitaiError("Civitai image job timed out.")
        sleeper(interval)
    return last


def _done(payload: dict) -> bool:
    status = str(payload.get("status") or payload.get("state") or "").lower()
    if status in {"succeeded", "completed", "success", "done"}:
        return True
    return bool(_blob_urls(payload)) and status not in {"failed", "error", "cancelled", "canceled"}


def _failed(payload: dict) -> bool:
    status = str(payload.get("status") or payload.get("state") or "").lower()
    return status in {"failed", "error", "cancelled", "canceled", "rejected"}


def _blob_urls(payload: dict) -> list[str]:
    found: list[str] = []
    steps = payload.get("steps") if isinstance(payload, dict) else None
    if not isinstance(steps, list):
        steps = payload.get("result", {}).get("steps") if isinstance(payload.get("result"), dict) else []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        output = step.get("output") if isinstance(step.get("output"), dict) else step
        blobs = output.get("blobs") if isinstance(output, dict) else None
        images = output.get("images") if isinstance(output, dict) else None
        for blob in blobs if isinstance(blobs, list) else []:
            if isinstance(blob, dict) and blob.get("url"):
                found.append(str(blob["url"]))
            elif isinstance(blob, str):
                found.append(blob)
        for image in images if isinstance(images, list) else []:
            if isinstance(image, dict) and image.get("url"):
                found.append(str(image["url"]))
            elif isinstance(image, str):
                found.append(image)
    return found


def _request_json(opener, url: str, key: str, body: dict | None, *, timeout: float) -> dict:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    raw, status = _read(opener, request, timeout, key)
    if status >= 400:
        raise CivitaiError(public_error(status, raw.decode("utf-8", "replace")[:400]))
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise CivitaiError("Civitai image job failed.") from exc
    if not isinstance(parsed, dict):
        raise CivitaiError("Civitai image job failed.")
    return parsed


def _download(opener, url: str, key: str) -> tuple[bytes, str]:
    request = Request(url, method="GET")
    raw, status = _read(opener, request, 60, key)
    if status >= 400 or not raw:
        raise CivitaiError("Civitai returned no image.")
    if raw.startswith(b"\xff\xd8"):
        return raw, ".jpg"
    return raw, ".png"


def _read(opener, request: Request, timeout: float, key: str) -> tuple[bytes, int]:
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        status = int(getattr(exc, "code", 400) or 400)
    except CivitaiError:
        raise
    except Exception as exc:
        detail = str(exc)
        if key and key in detail:
            detail = "request failed"
        raise CivitaiError(public_error(0, detail)) from None
    if key.encode() in raw:
        raw = raw.replace(key.encode(), b"")
    return raw, status


def _note_buzz(payload: dict) -> str:
    cost = buzz_cost(payload)
    if cost:
        print(f"civitai buzz cost={cost}", file=sys.stderr)
    return cost


def _find_buzz(node: object) -> object | None:
    if isinstance(node, dict):
        for name in ("buzz", "buzzCost", "buzz_cost", "cost"):
            if name in node and isinstance(node[name], (int, float, str)) and str(node[name]).strip():
                return node[name]
        for value in node.values():
            found = _find_buzz(value)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_buzz(value)
            if found is not None:
                return found
    return None


def _own(path: Path) -> None:
    try:
        os.chown(path, 10000, 10000)
    except OSError:
        pass
    try:
        path.chmod(0o644)
    except OSError:
        pass


def _send_photo(token: str, chat_id: str, thread_id: str, path: Path, opener) -> None:
    boundary = "----civitai"
    payload = path.read_bytes()
    filename = path.name
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="message_thread_id"\r\n\r\n{thread_id}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode()
    body = head + payload + f"\r\n--{boundary}--\r\n".encode()
    request = Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with opener(request, timeout=60) as response:
            raw = response.read()
    except Exception as exc:
        detail = str(exc)
        if token and token in detail:
            detail = "telegram send failed"
        raise CivitaiError(detail[:160] or "telegram send failed") from None
    if token.encode() in raw:
        raw = raw.replace(token.encode(), b"")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise CivitaiError("telegram send failed") from exc
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        raise CivitaiError("telegram send rejected")
