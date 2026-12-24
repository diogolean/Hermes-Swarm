"""Civitai image jobs.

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

# Private LoRA "Nerd Greta" (model 3069343, version 3495582) on Z-Image Turbo.
GRETA_LORA_AIR = "urn:air:zimageturbo:lora:civitai:3069343@3495582"
DEFAULT_TRIGGER = "Nerd Greta"
GRETA_DESCRIPTION = (
    "Nerd Greta, This is a photograph of a young adult woman with fair skin and freckles, "
    "brown hair tied in a messy bun, wearing black rectangular thick-rimmed glasses, "
    "curvy figure with a large bust, slim waist and wide hips with a full round butt,"
)
FULL_BODY_FRAMING = "full length photo, head to toe, feet visible"
BATCH_PROMPT_GUIDE = (
    "Write each prompt yourself, then submit the list with no further model calls. "
    "Start every prompt with the fixed Greta description unless the operator asked to change her look: "
    f"{GRETA_DESCRIPTION} Then the scene. "
    f"When the operator asks for a full body, include '{FULL_BODY_FRAMING}' in every prompt."
)
ORCHESTRATION = "https://orchestration.civitai.com"
KEY_NAME = "CIVITAI_API_KEY"
_FAILED = {"failed", "expired", "canceled"}
_ZIMAGE = {
    "base": {"cfg": 4.0, "steps": 25},
    "turbo": {"cfg": 1.0, "steps": 10},
}


class CivitaiError(ValueError):
    """A public Civitai failure. The message never includes the API key."""


def text_to_image_request(
    *,
    prompt: str,
    negative_prompt: str = "",
    width: int | None = None,
    height: int | None = None,
    steps: int | None = None,
    cfg: float | None = None,
    seed: int | None = None,
    quantity: int = 1,
    model: str = "",
    lora: str = GRETA_LORA_AIR,
    lora_strength: float = 1.0,
    trigger_word: str = "",
    preview: bool = False,
    allow_mature: bool = False,
    nsfw: bool = False,
) -> tuple[str, dict]:
    """Return the submit URL and the workflow body."""
    count = max(1, min(4, int(quantity or 1)))
    mature = bool(allow_mature or nsfw)
    query = "wait=120&whatif=true" if preview else "wait=120"
    url = f"{ORCHESTRATION}/v2/consumer/workflows?{query}"
    chosen = (model or "").strip()
    word = _trigger(trigger_word)
    text = _with_trigger(prompt, word, bool(lora))
    if _is_flux(chosen):
        step_input: dict = {
            "prompt": text,
            "model": chosen,
            "width": int(width if width is not None else 1024),
            "height": int(height if height is not None else 1024),
            "steps": int(steps if steps is not None else 28),
            "cfgScale": float(cfg if cfg is not None else 3.5),
            "quantity": count,
        }
        if lora:
            step_input["additionalNetworks"] = {lora: {"strength": float(lora_strength)}}
        step_type = "textToImage"
    else:
        preset_name = "base" if chosen.lower() == "base" else "turbo"
        preset = _ZIMAGE[preset_name]
        step_input = {
            "engine": "sdcpp",
            "ecosystem": "zImage",
            "model": preset_name,
            "operation": "createImage",
            "prompt": text,
            "width": int(width if width is not None else 832),
            "height": int(height if height is not None else 1216),
            "cfgScale": float(cfg if cfg is not None else preset["cfg"]),
            "steps": int(steps if steps is not None else preset["steps"]),
            "quantity": count,
        }
        if lora:
            step_input["loras"] = {lora: float(lora_strength)}
        step_type = "imageGen"
    if negative_prompt:
        step_input["negativePrompt"] = negative_prompt
    if seed is not None and str(seed) != "":
        step_input["seed"] = int(seed)
    body = {
        "allowMatureContent": mature,
        "steps": [{"$type": step_type, "input": step_input}],
    }
    return url, body


def cancel_workflow_request(job_id: str) -> tuple[str, dict]:
    """Return the cancel URL and body. PUT status ``canceled`` stops the job."""
    return f"{ORCHESTRATION}/v2/consumer/workflows/{job_id}", {"status": "canceled"}


def workflow_poll_url(job_id: str) -> str:
    return f"{ORCHESTRATION}/v2/consumer/workflows/{job_id}?wait=60"


def public_error(status: int, text: str) -> str:
    low = (text or "").lower()
    if status == 402 or ("buzz" in low and any(word in low for word in ("insufficient", "not enough", "balance", "payment"))):
        return "Civitai refused the job: not enough Buzz."
    if any(word in low for word in ("withheld", "moderat", "blocked", "policy", "tos violation", "disallowed")):
        return "Civitai withheld this image (mature content or moderation)."
    return "Civitai image job failed."


def buzz_cost(payload: object) -> str:
    total = _cost_total(payload)
    if total is not None and str(total).strip():
        return str(total)
    found = _find_buzz(payload)
    return "" if found is None else str(found)


def generate(
    home: Path,
    prompt: str,
    *,
    opener,
    negative_prompt: str = "",
    width: int | None = None,
    height: int | None = None,
    steps: int | None = None,
    cfg: float | None = None,
    seed: int | None = None,
    quantity: int = 1,
    model: str = "",
    lora: str = GRETA_LORA_AIR,
    lora_strength: float = 1.0,
    trigger_word: str = "",
    preview: bool = False,
    allow_mature: bool = False,
    nsfw: bool = False,
    agent: str = "civitai-expert",
    batch: str = "",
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
        preview=preview,
        allow_mature=allow_mature,
        nsfw=nsfw,
    )
    if not preview:
        _live(home, agent, "Sending prompt to Civitai", batch=batch)
    submitted = _request_json(opener, url, key, body, timeout=150)
    cost = _note_buzz(submitted)
    if preview:
        shown = f"Buzz estimate: {cost}" if cost else "Civitai cost preview returned no Buzz figure."
        return {"paths": [], "markers": [], "buzz": cost, "preview": True, "text": shown}
    _live(home, agent, _civitai_phase(submitted), batch=batch)
    job_id = str(submitted.get("id") or submitted.get("workflowId") or submitted.get("token") or "")
    payload = submitted
    if not _done(payload):
        if not job_id:
            raise CivitaiError("Civitai image job failed.")
        payload = _poll(
            opener,
            job_id,
            key,
            timeout=timeout,
            interval=interval,
            sleeper=sleeper,
            on_status=lambda row: _live(home, agent, _civitai_phase(row), batch=batch),
        )
        cost = _note_buzz(payload) or cost
    _live(home, agent, "Saving image", batch=batch)
    urls = _image_urls(payload)
    if not urls:
        if _withheld(payload):
            raise CivitaiError("Civitai withheld this image (mature content or moderation).")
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
        relative = f"civitai/{stamp}/{name}"
        markers.append(f"[[herdz-image:{relative}]]")
        from hermes_swarm.media_library import remember_image

        remember_image(Path(home), relative, agent=agent, batch=batch, buzz=cost)
        try:
            # Auto-save to Google Drive (Civitai folder). Never breaks generation or the viewer.
            from hermes_swarm.runpod_drive import upload_media_to_drive

            upload_media_to_drive(
                Path(home),
                target,
                opener=opener,
                category="models",
                model_name="Nerd Greta",
                media_kind="image",
                month=stamp[:7],
                root="Civitai",
            )
        except Exception:
            pass
    count = len(paths)
    lines = [f"{count} image." if count == 1 else f"{count} images."]
    if cost:
        lines.append(f"Buzz cost: {cost}.")
    lines.extend(markers)
    if markers and not batch:
        from hermes_swarm.media_library import publish_chat

        publish_chat(Path(home), agent, "\n".join(markers), kind="image")
    return {"paths": paths, "markers": markers, "buzz": cost, "text": "\n".join(lines)}


def run_batch(
    home: Path,
    prompts: list[str],
    *,
    opener,
    agent: str = "civitai-expert",
    buzz_cap: float = 0,
    batch_id: str = "",
    pause: float = 2,
    retries: int = 2,
    sleeper=time.sleep,
    model: str = "",
    lora: str = GRETA_LORA_AIR,
) -> dict:
    """Submit prompts one by one. No model call. Stops at the Buzz cap."""
    from hermes_swarm.media_library import MediaError, write_batch, zip_marker

    rows = [str(item).strip() for item in prompts if str(item).strip()]
    if not rows:
        raise CivitaiError("A batch needs at least one prompt.")
    cap = float(buzz_cap or 0)
    if cap <= 0:
        raise CivitaiError("Set a Buzz cap for the batch.")
    ident = batch_id or uuid.uuid4().hex[:12]
    record = {
        "id": ident,
        "agent": agent,
        "status": "running",
        "done": 0,
        "total": len(rows),
        "buzz": "0",
        "buzz_cap": str(cap),
        "files": [],
        "error": "",
    }
    try:
        write_batch(Path(home), record)
    except MediaError as exc:
        raise CivitaiError(str(exc)) from exc
    spent = 0.0
    for index, prompt in enumerate(rows):
        if spent >= cap:
            record["status"] = "capped"
            record["error"] = f"Stopped at the Buzz cap ({cap})."
            break
        result = _batch_one(
            home,
            prompt,
            opener=opener,
            agent=agent,
            batch=ident,
            model=model,
            lora=lora,
            retries=retries,
            pause=pause,
            sleeper=sleeper,
        )
        if result.get("error"):
            record["status"] = "stopped"
            record["error"] = str(result["error"])
            break
        spent += _number(result.get("buzz"))
        record["buzz"] = _buzz_label(spent)
        record["done"] = index + 1
        fresh = [_relative(path) for path in result.get("paths") or []]
        record["files"] = list(record["files"]) + fresh
        record["status"] = "running"
        write_batch(Path(home), record)
        _announce_batch(Path(home), agent, ident, record, fresh)
        if index + 1 < len(rows) and spent < cap:
            sleeper(pause)
    else:
        record["status"] = "done"
    if record["status"] == "running":
        record["status"] = "done"
    write_batch(Path(home), record)
    marker = zip_marker(agent=agent, batch=ident)
    from hermes_swarm.media_library import publish_chat

    closing = (
        f"Batch {ident} {record['status']}. {record['done']} of {record['total']} images. "
        f"Buzz {record['buzz']} of {record['buzz_cap']}.\n{marker}"
    )
    if record["error"]:
        closing = record["error"] + "\n" + closing
    publish_chat(
        Path(home),
        agent,
        closing,
        kind="batch",
        key=f"batch:{ident}:done",
        fields={
            "batch": ident,
            "done": record["done"],
            "total": record["total"],
            "buzz": record["buzz"],
            "status": record["status"],
            "label": "Building zip" if record["status"] == "done" else f"Batch {record['status']}",
        },
    )
    record["text"] = closing
    return record


def _announce_batch(home: Path, agent: str, batch_id: str, record: dict, files: list[str]) -> None:
    from hermes_swarm.media_library import publish_chat

    fields = {
        "batch": batch_id,
        "done": record["done"],
        "total": record["total"],
        "buzz": record["buzz"],
        "status": record["status"],
    }
    fields["label"] = f"Generating {record['done']}/{record['total']} · {record['buzz']} Buzz spent"
    publish_chat(home, agent, "", kind="progress", fields=fields)
    for relative in files:
        if not relative:
            continue
        note = f"[[herdz-image:{relative}]]\n{record['done']}/{record['total']} · {record['buzz']} Buzz"
        publish_chat(home, agent, note, kind="image", key=f"batch:{batch_id}:{relative}", fields=fields)


def _live(home: Path, agent: str, label: str, *, batch: str = "") -> None:
    if not label:
        return
    from hermes_swarm.media_library import publish_chat

    fields = {"label": label}
    if batch:
        fields["batch"] = batch
    publish_chat(Path(home), agent, "", kind="progress", fields=fields)


def _civitai_phase(payload: dict) -> str:
    status = _status(payload)
    if status in {"unassigned", "preparing", "scheduled"}:
        return "Civitai: preparing"
    if status == "processing":
        return "Civitai: generating"
    if status == "succeeded":
        return "Saving image"
    return "Civitai: generating"


def _batch_one(home, prompt, *, opener, agent, batch, model, lora, retries, pause, sleeper) -> dict:
    last = "Civitai image job failed."
    for attempt in range(retries + 1):
        try:
            return generate(
                home,
                prompt,
                opener=opener,
                agent=agent,
                batch=batch,
                model=model,
                lora=lora,
                allow_mature=False,
            )
        except CivitaiError as exc:
            last = str(exc)
            if _permanent(last) or attempt >= retries:
                return {"error": last, "paths": [], "buzz": ""}
            sleeper(pause)
    return {"error": last, "paths": [], "buzz": ""}


def _permanent(message: str) -> bool:
    low = message.lower()
    return any(word in low for word in ("not enough buzz", "withheld", "moderation", "not connected", "prompt is required"))


def _buzz_label(value: object) -> str:
    number = _number(value)
    if number == int(number):
        return str(int(number))
    return str(number)


def _number(value: object) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _relative(path: str) -> str:
    text = str(path).replace("\\", "/")
    marker = "/media/"
    if marker in text:
        return text.split(marker, 1)[1]
    return Path(text).name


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


def _poll(opener, job_id: str, key: str, *, timeout: float, interval: float, sleeper, on_status=None) -> dict:
    deadline = time.monotonic() + timeout
    url = workflow_poll_url(job_id)
    last = {}
    while True:
        last = _request_json(opener, url, key, None, timeout=90)
        _note_buzz(last)
        if on_status is not None:
            on_status(last)
        if _done(last):
            return last
        if _failed(last):
            raise CivitaiError(_status_error(last))
        if time.monotonic() >= deadline:
            _cancel(opener, job_id, key)
            raise CivitaiError("Civitai image job timed out. The workflow was canceled.")
        sleeper(interval)
    return last


def _cancel(opener, job_id: str, key: str) -> None:
    url, body = cancel_workflow_request(job_id)
    try:
        _request_json(opener, url, key, body, timeout=30, method="PUT")
    except CivitaiError:
        return


def _status(payload: dict) -> str:
    return str(payload.get("status") or payload.get("state") or "").lower()


def _done(payload: dict) -> bool:
    status = _status(payload)
    if status == "succeeded":
        return True
    return bool(_image_urls(payload)) and status not in _FAILED


def _failed(payload: dict) -> bool:
    return _status(payload) in _FAILED


def _status_error(payload: dict) -> str:
    status = _status(payload)
    if status == "expired":
        return "Civitai image job expired."
    if status == "canceled":
        return "Civitai canceled the image job."
    if _withheld(payload):
        return "Civitai withheld this image (mature content or moderation)."
    return public_error(0, json.dumps(payload)[:400])


def _image_urls(payload: dict) -> list[str]:
    found: list[str] = []
    for image in _images(payload):
        if isinstance(image, str) and image:
            found.append(image)
            continue
        if not isinstance(image, dict):
            continue
        if image.get("available") is False or image.get("blocked") or image.get("withheld"):
            continue
        url = image.get("url")
        if url:
            found.append(str(url))
    return found


def _withheld(payload: dict) -> bool:
    if _image_urls(payload):
        return False
    images = _images(payload)
    if images:
        return True
    text = " ".join(_error_text(payload)).lower()
    return any(word in text for word in ("withheld", "blocked", "moderation"))


def _error_text(node: object, depth: int = 0) -> list[str]:
    if depth > 5:
        return []
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"reason", "error", "detail", "message", "blockedReason"} and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_error_text(value, depth + 1))
    elif isinstance(node, list):
        for value in node:
            found.extend(_error_text(value, depth + 1))
    return found


def _images(payload: dict) -> list:
    steps = payload.get("steps") if isinstance(payload, dict) else None
    if not isinstance(steps, list):
        result = payload.get("result") if isinstance(payload, dict) else None
        steps = result.get("steps") if isinstance(result, dict) else []
    if not isinstance(steps, list) or not steps or not isinstance(steps[0], dict):
        return []
    output = steps[0].get("output") if isinstance(steps[0].get("output"), dict) else {}
    images = output.get("images") if isinstance(output, dict) else None
    return images if isinstance(images, list) else []


def _request_json(opener, url: str, key: str, body: dict | None, *, timeout: float, method: str = "") -> dict:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    verb = method or ("POST" if data is not None else "GET")
    request = Request(url, data=data, headers=headers, method=verb)
    raw, status = _read(opener, request, timeout, key)
    if status >= 400:
        raise CivitaiError(public_error(status, raw.decode("utf-8", "replace")[:400]))
    if not raw.strip():
        return {}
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
    if raw.startswith(b"\x89PNG"):
        return raw, ".png"
    return raw, ".jpg"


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


def _cost_total(node: object) -> object | None:
    if isinstance(node, dict):
        cost = node.get("cost")
        if isinstance(cost, dict) and cost.get("total") not in (None, ""):
            return cost.get("total")
        for value in node.values():
            found = _cost_total(value)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _cost_total(value)
            if found is not None:
                return found
    return None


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


def _trigger(explicit: str) -> str:
    word = (explicit or "").strip()
    if word:
        return word
    env = os.environ.get("CIVITAI_LORA_TRIGGER", "").strip()
    return env or DEFAULT_TRIGGER


def _with_trigger(prompt: str, word: str, use_lora: bool) -> str:
    text = (prompt or "").strip()
    if not use_lora:
        return text
    lowered = text.lower()
    if "this is a photograph of a young adult woman" in lowered or "curvy figure with a large bust" in lowered:
        return text
    scene = text
    lead = (word or DEFAULT_TRIGGER).lower()
    if lowered.startswith(lead):
        scene = text[len(lead) :].lstrip(" ,")
    if not scene:
        return GRETA_DESCRIPTION.rstrip(",")
    return f"{GRETA_DESCRIPTION} {scene}"


def _is_flux(model: str) -> bool:
    folded = model.lower()
    return folded.startswith("urn:air:flux") or folded in {"flux", "flux1"}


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
        f"Content-Type: {'image/jpeg' if path.suffix.lower() in {'.jpg', '.jpeg'} else 'image/png'}\r\n\r\n"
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
