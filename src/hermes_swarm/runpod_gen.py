"""RunPod pod control and ComfyUI image/video jobs.

Secrets stay in the link store. Public errors never include them.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.request import Request

from hermes_swarm.link_store import granted_api_named, granted_ssh
from hermes_swarm.lora_registry import find_lora, sync_pending
from hermes_swarm.media_library import publish_chat, remember_image

REST = "https://api.runpod.io/v2"
IDLE_DEFAULT = 30


class RunPodError(ValueError):
    """A public RunPod failure. The message has no secret."""


def comfy_base(pod_id: str, configured: str = "") -> str:
    if configured.strip():
        return configured.strip().rstrip("/")
    if not pod_id.strip():
        raise RunPodError("pod id is not configured")
    return f"https://{pod_id.strip()}-8188.proxy.runpod.net"


def image_workflow(lora: dict, prompt: str, *, seed: int = 1) -> dict:
    """ComfyUI graph for one still. Sophie uses SDXL; Greta uses Z-Image Turbo."""
    base = str(lora.get("base") or "sdxl")
    filename = str(lora.get("filename") or "lora.safetensors")
    checkpoint = "cyberrealisticXL_v10.safetensors" if base == "sdxl" else "zImageTurbo.safetensors"
    width, height = (832, 1216) if base != "sdxl" else (832, 1216)
    steps, cfg = (10, 1.0) if "z-image" in base or base == "z-image-turbo" else (28, 5.0)
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": checkpoint}},
        "2": {
            "class_type": "LoraLoader",
            "inputs": {
                "lora_name": filename,
                "strength_model": 1.0,
                "strength_clip": 1.0,
                "model": ["1", 0],
                "clip": ["1", 1],
            },
        },
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 1]}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 1]}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
        "6": {
            "class_type": "KSampler",
            "inputs": {
                "seed": int(seed),
                "steps": steps,
                "cfg": cfg,
                "sampler_name": "euler",
                "scheduler": "normal",
                "denoise": 1.0,
                "model": ["2", 0],
                "positive": ["3", 0],
                "negative": ["4", 0],
                "latent_image": ["5", 0],
            },
        },
        "7": {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["1", 2]}},
        "8": {"class_type": "SaveImage", "inputs": {"filename_prefix": "herdz", "images": ["7", 0]}},
    }


def video_workflow(image_name: str, prompt: str, *, seed: int = 1) -> dict:
    """Wan 2.2 I2V 14B graph. The source image is a ComfyUI input name."""
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "2": {
            "class_type": "WanImageToVideo",
            "inputs": {"image": ["1", 0], "prompt": prompt, "seed": int(seed), "model": "wan2.2-i2v-14b"},
        },
        "3": {"class_type": "SaveVideo", "inputs": {"video": ["2", 0], "filename_prefix": "herdz-video"}},
    }


def pod_status(home: Path, agent: str, *, opener, pod_id: str = "") -> dict:
    key = _api_key(home, agent)
    pod = pod_id or _pod_id(home, agent, opener=opener)
    payload = _get(opener, f"{REST}/pods/{pod}", key)
    runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else {}
    stats_ok = False
    try:
        _get(opener, comfy_base(pod) + "/system_stats", "")
        stats_ok = True
    except RunPodError:
        stats_ok = False
    gpu = payload.get("gpu")
    gpu_id = gpu.get("id") if isinstance(gpu, dict) else gpu
    return {
        "id": pod,
        "status": str(payload.get("status") or payload.get("desiredStatus") or ""),
        "gpu": str(gpu_id or payload.get("gpuTypeId") or runtime.get("gpu") or ""),
        "cost_per_hr": payload.get("cost") or payload.get("costPerHr") or payload.get("cost_per_hr") or "",
        "uptime": payload.get("uptimeSeconds") or runtime.get("uptime") or "",
        "comfyui": stats_ok,
    }


def start_pod(home: Path, agent: str, *, opener, confirm: bool, pod_id: str = "", ssh_runner=None) -> dict:
    if _confirm_required(home, agent) and not confirm:
        status = pod_status(home, agent, opener=opener, pod_id=pod_id)
        cost = status.get("cost_per_hr") or "unknown"
        raise RunPodError(f"Confirm start. Cost is {cost} per hour.")
    key = _api_key(home, agent)
    pod = pod_id or _pod_id(home, agent, opener=opener)
    _post(opener, f"{REST}/pods/{pod}/action", key, {"action": "start"})
    ready = False
    for _ in range(30):
        try:
            _get(opener, comfy_base(pod) + "/system_stats", "")
            ready = True
            break
        except RunPodError:
            time.sleep(2)
    synced = sync_pending(home, agent, runner=ssh_runner, pod_running=ready)
    touch_activity(home, pod)
    status = pod_status(home, agent, opener=opener, pod_id=pod)
    status["ready"] = ready
    status["synced"] = [row.get("id") for row in synced if row.get("status") == "synced"]
    return status


def stop_pod(home: Path, agent: str, *, opener, pod_id: str = "") -> dict:
    key = _api_key(home, agent)
    pod = pod_id or _pod_id(home, agent, opener=opener)
    _post(opener, f"{REST}/pods/{pod}/action", key, {"action": "stop"})
    return {"id": pod, "status": "stopped"}


def ssh_exec(home: Path, agent: str, command: str, *, runner=None, opener=None) -> str:
    text = (command or "").strip()
    if not text:
        raise RunPodError("command is required")
    if opener is None:
        import urllib.request

        opener = urllib.request.urlopen
    ssh = resolve_ssh(home, agent, opener=opener)
    output = _ssh(ssh, text, runner=runner)
    return _redact(output, ssh)


def generate_images(
    home: Path,
    agent: str,
    prompts: list[str],
    *,
    opener,
    lora_name: str,
    base_url: str = "",
    pod_id: str = "",
) -> dict:
    rows = [item.strip() for item in prompts if item and item.strip()]
    if not rows:
        raise RunPodError("a prompt is required")
    lora = find_lora(home, lora_name) or find_lora(home, "greta")
    if lora is None:
        raise RunPodError("LoRA not found")
    pod = pod_id or _pod_id(home, agent, opener=opener)
    root = base_url or comfy_base(pod)
    paths: list[str] = []
    markers: list[str] = []
    batch = uuid.uuid4().hex[:12]
    stamp = date.today().isoformat()
    folder = Path(home) / "media" / "runpod" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    for index, prompt in enumerate(rows, start=1):
        publish_chat(
            Path(home),
            agent,
            "",
            kind="progress",
            fields={"label": f"RunPod: generating {index}/{len(rows)}", "done": index - 1, "total": len(rows), "batch": batch},
        )
        graph = image_workflow(lora, prompt, seed=index)
        queued = _post(opener, root + "/prompt", "", {"prompt": graph})
        prompt_id = str(queued.get("prompt_id") or "")
        history = _wait_history(opener, root, prompt_id)
        filename = _first_output(history, prompt_id, image=True)
        data = _get_bytes(opener, root + f"/view?filename={filename}&type=output")
        name = f"{uuid.uuid4().hex[:12]}.png"
        target = folder / name
        target.write_bytes(data)
        relative = f"runpod/{stamp}/{name}"
        remember_image(Path(home), relative, agent=agent, batch=batch)
        paths.append(str(target))
        markers.append(f"[[herdz-image:{relative}]]")
        publish_chat(Path(home), agent, markers[-1], kind="image", key=f"runpod:{batch}:{relative}")
    touch_activity(home, pod)
    text = f"{len(paths)} image." if len(paths) == 1 else f"{len(paths)} images."
    if len(paths) > 1:
        text += f"\n[[herdz-zip:batch={batch}&agent={agent}]]"
    text += "\n" + "\n".join(markers)
    return {"paths": paths, "batch": batch, "text": text}


def generate_video(home: Path, agent: str, image_path: str, prompt: str, *, opener, base_url: str = "", pod_id: str = "") -> dict:
    source = Path(image_path)
    if not source.is_file():
        raise RunPodError("source image not found")
    pod = pod_id or _pod_id(home, agent, opener=opener)
    root = base_url or comfy_base(pod)
    publish_chat(Path(home), agent, "", kind="progress", fields={"label": "RunPod: generating video"})
    graph = video_workflow(source.name, prompt)
    queued = _post(opener, root + "/prompt", "", {"prompt": graph, "source": source.name})
    prompt_id = str(queued.get("prompt_id") or "")
    history = _wait_history(opener, root, prompt_id)
    filename = _first_output(history, prompt_id, image=False)
    data = _get_bytes(opener, root + f"/view?filename={filename}&type=output")
    stamp = date.today().isoformat()
    suffix = Path(filename).suffix.lower() or ".mp4"
    if suffix not in {".mp4", ".webm", ".webp"}:
        suffix = ".mp4"
    folder = Path(home) / "media" / "runpod" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex[:12]}{suffix}"
    (folder / name).write_bytes(data)
    relative = f"runpod/{stamp}/{name}"
    remember_image(Path(home), relative, agent=agent)
    touch_activity(home, pod)
    marker = f"[[herdz-video:{relative}]]" if suffix != ".webp" else f"[[herdz-image:{relative}]]"
    return {"path": str(folder / name), "text": f"1 video.\n{marker}"}


def touch_activity(home: Path, pod_id: str, *, now: float | None = None) -> None:
    path = Path(home) / "swarm-bot" / "runpod-activity.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _activity(home)
    data[pod_id or "default"] = {"at": float(now if now is not None else time.time()), "running": False}
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")


def _write_activity(home: Path, data: dict) -> None:
    path = Path(home) / "swarm-bot" / "runpod-activity.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")


def _already_stopped(status: str) -> bool:
    return status.strip().upper() in {"EXITED", "STOPPED", "TERMINATED"}


def idle_watch(home: Path, agent: str, *, opener, now: float | None = None, idle_minutes: int = IDLE_DEFAULT) -> list[str]:
    """Stop a pod that has been idle longer than the limit and has no running job."""
    stamp = float(now if now is not None else time.time())
    stopped = []
    data = _activity(home)
    changed = False
    for pod, row in list(data.items()):
        if not isinstance(row, dict) or row.get("running"):
            continue
        at = float(row.get("at") or 0)
        age = stamp - at
        if age < max(1, int(idle_minutes)) * 60:
            continue
        if row.get("idle_handled") == at or row.get("idle_failed") == at:
            continue
        try:
            current = str(pod_status(home, agent, opener=opener, pod_id=pod).get("status") or "")
        except RunPodError:
            row["idle_failed"] = at
            data[pod] = row
            changed = True
            continue
        if _already_stopped(current):
            row["idle_handled"] = at
            data[pod] = row
            changed = True
            continue
        try:
            stop_pod(home, agent, opener=opener, pod_id=pod)
        except RunPodError:
            row["idle_failed"] = at
            data[pod] = row
            changed = True
            continue
        publish_chat(Path(home), agent, "RunPod stopped after idle time.", kind="batch", key=f"idle:{pod}:{int(at)}")
        row["idle_handled"] = at
        data[pod] = row
        changed = True
        stopped.append(pod)
    if changed:
        _write_activity(home, data)
    return stopped


def _activity(home: Path) -> dict:
    path = Path(home) / "swarm-bot" / "runpod-activity.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _api_key(home: Path, agent: str) -> str:
    key = granted_api_named(home, agent, "runpod") or os.environ.get("RUNPOD_API_KEY", "").strip()
    if not key:
        raise RunPodError("RunPod is not connected.")
    return key


def _pod_id(home: Path, agent: str, *, opener=None) -> str:
    ssh = granted_ssh(home, agent) or {}
    pod = str(ssh.get("pod_id") or os.environ.get("RUNPOD_POD_ID") or "").strip()
    if pod:
        return pod
    if opener is None:
        raise RunPodError("pod id is not configured")
    return _primary_pod_id(home, agent, opener=opener)


def _primary_pod_id(home: Path, agent: str, *, opener) -> str:
    key = _api_key(home, agent)
    payload = _get(opener, f"{REST}/pods", key)
    rows = payload.get("pods") if isinstance(payload.get("pods"), list) else []
    pods = [row for row in rows if isinstance(row, dict) and str(row.get("id") or "").strip()]
    if not pods:
        raise RunPodError("pod id is not configured")
    running = [row for row in pods if str(row.get("status") or row.get("desiredStatus") or "").upper() == "RUNNING"]
    chosen = running[0] if running else pods[0]
    return str(chosen.get("id") or "").strip()


def _ssh_endpoint(payload: dict) -> dict:
    block = payload.get("ssh") if isinstance(payload.get("ssh"), dict) else {}
    for name in ("direct", "proxy"):
        item = block.get(name)
        if isinstance(item, dict) and str(item.get("host") or "").strip() and str(item.get("username") or "").strip():
            return {
                "host": str(item.get("host") or "").strip(),
                "port": int(item.get("port") or 22),
                "username": str(item.get("username") or "").strip(),
            }
    return {}


def resolve_ssh(home: Path, agent: str, *, opener) -> dict:
    """Fill missing SSH host, port, and username from the RunPod pod."""
    ssh = dict(granted_ssh(home, agent) or {})
    if not ssh:
        raise RunPodError("no SSH connection is granted to this agent")
    if str(ssh.get("host") or "").strip() and str(ssh.get("username") or "").strip():
        ssh["port"] = int(ssh.get("port") or 22)
        return ssh
    pod = _pod_id(home, agent, opener=opener)
    payload = _get(opener, f"{REST}/pods/{pod}", _api_key(home, agent))
    endpoint = _ssh_endpoint(payload)
    if not endpoint:
        raise RunPodError("RunPod SSH is not ready")
    if not str(ssh.get("host") or "").strip():
        ssh["host"] = endpoint["host"]
        ssh["port"] = endpoint["port"]
    if not str(ssh.get("username") or "").strip():
        ssh["username"] = endpoint["username"]
    ssh["port"] = int(ssh.get("port") or endpoint["port"] or 22)
    ssh["pod_id"] = str(ssh.get("pod_id") or pod)
    return ssh


def _confirm_required(home: Path, agent: str) -> bool:
    try:
        from hermes_swarm.access_mode import read_access
    except ImportError:
        return True
    try:
        return bool(read_access(home, agent).get("confirm_sends", True))
    except Exception:
        return True


def _wait_history(opener, root: str, prompt_id: str, *, tries: int = 40) -> dict:
    if not prompt_id:
        raise RunPodError("ComfyUI did not return a job id")
    for _ in range(tries):
        history = _get(opener, f"{root}/history/{prompt_id}", "")
        if prompt_id in history or history.get("outputs"):
            return history
        time.sleep(1)
    raise RunPodError("ComfyUI job timed out")


def _first_output(history: dict, prompt_id: str, *, image: bool) -> str:
    block = history.get(prompt_id) if isinstance(history.get(prompt_id), dict) else history
    outputs = block.get("outputs") if isinstance(block, dict) else {}
    if not isinstance(outputs, dict):
        raise RunPodError("ComfyUI returned no output")
    for node in outputs.values():
        if not isinstance(node, dict):
            continue
        key = "images" if image else "gifs"
        items = node.get(key) or node.get("videos") or node.get("images") or []
        if isinstance(items, list) and items and isinstance(items[0], dict) and items[0].get("filename"):
            return str(items[0]["filename"])
    raise RunPodError("ComfyUI returned no output")


def _get(opener, url: str, key: str) -> dict:
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request(url, headers=headers, method="GET")
    raw = _read(opener, request, key)
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except json.JSONDecodeError as exc:
        raise RunPodError("RunPod returned no JSON") from exc
    return payload if isinstance(payload, dict) else {}


def _get_bytes(opener, url: str) -> bytes:
    request = Request(url, method="GET")
    return _read(opener, request, "")


def _post(opener, url: str, key: str, body: dict) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    raw = _read(opener, request, key)
    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _read(opener, request: Request, key: str) -> bytes:
    try:
        with opener(request, timeout=60) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except Exception as exc:
        detail = str(exc)
        if key and key in detail:
            detail = "request failed"
        raise RunPodError(detail[:160] or "RunPod request failed") from None
    if status >= 400:
        raise RunPodError("RunPod request failed")
    if key and key.encode() in raw:
        raw = raw.replace(key.encode(), b"")
    return raw


def _ssh(ssh: dict, command: str, *, runner=None) -> str:
    import subprocess
    import tempfile

    run = runner or subprocess.run
    key_path = ""
    try:
        argv = ["ssh", "-p", str(int(ssh.get("port") or 22)), "-o", "StrictHostKeyChecking=accept-new"]
        if ssh.get("private_key"):
            handle = tempfile.NamedTemporaryFile("w", delete=False)
            from hermes_swarm.link_store import normalize_ssh_private_key

            handle.write(normalize_ssh_private_key(str(ssh.get("private_key"))))
            handle.close()
            key_path = handle.name
            os.chmod(key_path, 0o600)
            argv.extend(["-i", key_path])
        argv.extend([f"{ssh.get('username')}@{ssh.get('host')}", command])
        completed = run(argv, check=False, capture_output=True, text=True)
        return str(getattr(completed, "stdout", "") or getattr(completed, "stderr", "") or "")
    finally:
        if key_path:
            try:
                os.unlink(key_path)
            except OSError:
                pass


def _redact(text: str, ssh: dict) -> str:
    cleaned = text or ""
    for secret in (ssh.get("private_key"), ssh.get("password")):
        if secret:
            cleaned = cleaned.replace(str(secret), "")
    return cleaned[:4000]
