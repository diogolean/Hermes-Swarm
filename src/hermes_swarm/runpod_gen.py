"""RunPod pod control and ComfyUI image/video jobs.

Secrets stay in the link store. Public errors never include them.
"""

from __future__ import annotations

import json
import re
import threading
import math
import os
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from hermes_swarm.link_store import granted_api_named, granted_ssh
from hermes_swarm.lora_registry import find_lora, sync_pending
from hermes_swarm.media_library import publish_chat, remember_image

REST = "https://api.runpod.io/v2"
IDLE_DEFAULT = 180


class RunPodError(ValueError):
    """A public RunPod failure. The message has no secret."""


class BatchCancelledError(RunPodError):
    pass



# --- Live generation progress (stable start time, stage labels, run-log prompt record) ---
_GEN_CLOCK: dict[str, dict] = {}
_GEN_LOCK = threading.Lock()


def generation_started(agent: str, *, new: bool = False) -> float:
    """Stable epoch start for the agent's current generation (kept across stage 1 -> stage 2)."""
    now = time.time()
    with _GEN_LOCK:
        row = _GEN_CLOCK.get(agent)
        if new or not row or now - float(row.get("last") or 0) > 20 * 60:
            row = {"started_at": now, "last": now}
            _GEN_CLOCK[agent] = row
        row["last"] = now
        return float(row["started_at"])


def generation_touch(agent: str) -> None:
    with _GEN_LOCK:
        row = _GEN_CLOCK.get(agent)
        if row:
            row["last"] = time.time()


def _progress(home: Path, agent: str, label: str, status: str, *, stage: str = "", model: str = "",
              done: int | None = None, total: int | None = None, batch: str = "", started_at: float | None = None) -> None:
    fields: dict = {"label": label, "status": status}
    fields["started_at"] = float(started_at if started_at is not None else generation_started(agent))
    if stage:
        fields["stage"] = stage
    if model:
        fields["model"] = model
    if done is not None:
        fields["done"] = done
    if total is not None:
        fields["total"] = total
    if batch:
        fields["batch"] = batch
    generation_touch(agent)
    publish_chat(Path(home), agent, "", kind="progress", fields=fields)


def emit_batch_progress(
    home: Path,
    agent: str,
    label: str,
    status: str,
    *,
    stage: str = "image",
    model: str = "",
    done: int | None = None,
    total: int | None = None,
    batch: str = "",
    started_at: float | None = None,
    new: bool = False,
) -> None:
    if new:
        started_at = generation_started(agent, new=True)
    _progress(
        home,
        agent,
        label,
        status,
        stage=stage,
        model=model,
        done=done,
        total=total,
        batch=batch,
        started_at=started_at,
    )


def finalize_image_batch(
    home: Path,
    agent: str,
    *,
    batch: str,
    done: int,
    total: int,
    model_label: str,
    stopped: bool = False,
    prefix: str = "RunPod",
) -> None:
    short_model = model_label.replace(" (RunPod)", "")
    if stopped:
        _progress(
            home,
            agent,
            f"{prefix}: stopped at {done}/{total}",
            "stopped",
            stage="image",
            model=short_model,
            done=done,
            total=total,
            batch=batch,
        )
        if done > 1:
            publish_chat(
                Path(home),
                agent,
                f"{prefix} batch stopped at {done}/{total}.\nModel: {model_label}\n[[herdz-zip:batch={batch}&agent={agent}]]",
                kind="batch",
                key=f"runpod:zip:{batch}",
            )
    else:
        _progress(
            home,
            agent,
            f"{prefix}: done {done}/{total}",
            "done",
            stage="image",
            model=short_model,
            done=done,
            total=total,
            batch=batch,
        )
        if done > 1:
            publish_chat(
                Path(home),
                agent,
                f"{prefix} batch done ({done}/{total}).\nModel: {model_label}\n[[herdz-zip:batch={batch}&agent={agent}]]",
                kind="batch",
                key=f"runpod:zip:{batch}",
            )


def record_prompt_in_run_log(home: Path, agent: str, name: str, detail: str) -> None:
    """Store the crafted prompt as a step of the agent's current running run (visible in View log)."""
    try:
        from hermes_swarm.run_log import add_step

        folder = Path(home) / "swarm-bot" / "run-logs" / (re.sub(r"[^A-Za-z0-9._-]+", "-", agent or "general") or "general")
        index = folder / "index.json"
        if not index.is_file():
            return
        rows = json.loads(index.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            return
        run_id = ""
        for row in rows:
            if isinstance(row, dict) and str(row.get("status") or "") == "running":
                run_id = str(row.get("id") or "")
                break
        if not run_id and rows and isinstance(rows[0], dict):
            run_id = str(rows[0].get("id") or "")
        if run_id:
            add_step(Path(home), agent, run_id, name[:80], "ok", detail=detail[:3000])
    except Exception:
        return


def _record_sent_prompt(home: Path, agent: str, note: str) -> None:
    record_prompt_in_run_log(home, agent, "Input prompt sent to RunPod", note)


def _heartbeat(home: Path, agent: str, pod: str, label: str, *, stage: str, model: str):
    """on_tick callback: keep pod activity fresh and re-emit a running progress event with the stable start time."""
    def tick() -> None:
        touch_activity(home, pod, running=True)
        _progress(home, agent, label, "running", stage=stage, model=model)
    return tick

def comfy_base(pod_id: str, configured: str = "") -> str:
    if configured.strip():
        return configured.strip().rstrip("/")
    if not pod_id.strip():
        raise RunPodError("pod id is not configured")
    return f"https://{pod_id.strip()}-8188.proxy.runpod.net"



GRETA_PROPORTIONS = (
    "very curvy hourglass figure, very large full breasts, slim waist, wide hips, very large round butt"
)



def free_comfyui_vram(
    home: Path,
    agent: str,
    *,
    opener=None,
    pod_id: str = "",
    base_url: str = "",
    timeout: float = 5.0,
) -> bool:
    """Best-effort: ask ComfyUI to unload its models so the pod GPU VRAM is free for Qwen (Ollama).

    Uses the same ComfyUI proxy URL (comfy_base) and headers as the generation calls.
    Never raises: if the pod is off, ComfyUI is not up yet, or the pod id is unknown, returns False.
    """
    try:
        pod = pod_id or _pod_id(home, agent, opener=opener)
        root = base_url or comfy_base(pod)
        request = Request(
            root + "/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0"},
            method="POST",
        )
        with (opener or urlopen)(request, timeout=timeout) as response:
            response.read()
        return True
    except Exception:
        return False


OBLITERATED_PORT = 19123


def obliterated_root(pod_id: str) -> str:
    if not str(pod_id or "").strip():
        raise RunPodError("pod id is not configured")
    return f"https://{str(pod_id).strip()}-{OBLITERATED_PORT}.proxy.runpod.net"


def _obliterated_model_id(home: Path) -> str:
    """Configured Obliterated model id, if any. Never raises."""
    env_id = str(os.environ.get("RUNPOD_OBLITERATED_MODEL") or "").strip()
    path = Path(home) / "swarm-bot" / "runpod-chat.json"
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            row = loaded.get("obliterated") if isinstance(loaded.get("obliterated"), dict) else {}
            saved = str(row.get("id") or loaded.get("model") or "").strip()
            if saved:
                return saved
    return env_id


def _ollama_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    secret = str(os.environ.get("RUNPOD_CHAT_API_KEY") or "").strip()
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    return headers


def _read_json_body(response) -> dict:
    raw = response.read()
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw)
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def unload_obliterated_vram(
    home: Path,
    agent: str,
    *,
    opener=None,
    pod_id: str = "",
    timeout: float = 5.0,
) -> bool:
    """Best-effort: ask Ollama to drop Obliterated from VRAM (keep_alive 0) so ComfyUI can use the GPU.

    Never raises: if the pod is off, Ollama is not up yet, or the pod id is unknown, returns False.
    """
    try:
        pod = pod_id or _pod_id(home, agent, opener=opener)
        root = obliterated_root(pod)
        open_url = opener or urlopen
        headers = _ollama_headers()
        names: list[str] = []
        try:
            probe = Request(root + "/api/ps", headers=headers, method="GET")
            with open_url(probe, timeout=timeout) as response:
                payload = _read_json_body(response)
            rows = payload.get("models") if isinstance(payload.get("models"), list) else []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("name") or row.get("model") or "").strip()
                if name and name not in names:
                    names.append(name)
        except Exception:
            names = []
        if not names:
            configured = _obliterated_model_id(Path(home))
            if configured:
                names.append(configured)
        if not names:
            return False
        unloaded = False
        for name in names:
            request = Request(
                root + "/api/generate",
                data=json.dumps({"model": name, "prompt": "", "keep_alive": 0, "stream": False}).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with open_url(request, timeout=timeout) as response:
                response.read()
            unloaded = True
        return unloaded
    except Exception:
        return False


def prepare_gpu_for_comfyui(home: Path, agent: str, *, opener=None, pod_id: str = "") -> bool:
    """Unload Obliterated before a ComfyUI job. Failures stay non-fatal."""
    try:
        return bool(unload_obliterated_vram(Path(home), agent, opener=opener, pod_id=pod_id))
    except Exception:
        return False


def _identity_key(text: str) -> str:
    """Loose comparison key: lowercase, punctuation collapsed to single spaces."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _normalize_prompt_for_lora(lora: dict, prompt: str) -> str:
    """Inject the LoRA's saved identity prompt (from loras.json) when 'Always inject' is on.

    Strictly per-LoRA: if `inject_identity` is off or `identity_prompt` is empty
    (e.g. Sophie Bennet), the prompt is returned unchanged. Phrases from the identity
    prompt that are already present in the prompt are not repeated.
    """
    text = (prompt or "").strip()
    if not text:
        return text
    identity = str(lora.get("identity_prompt") or "").strip()
    inject = lora.get("inject_identity")
    if inject is None:
        inject = bool(identity)
    if not identity or not inject:
        return text
    prompt_key = " " + _identity_key(text) + " "
    phrases = [part.strip(" .,;") for part in identity.split(",")]
    missing = [part for part in phrases if part and (" " + _identity_key(part) + " ") not in prompt_key]
    if not missing:
        return text
    addition = ", ".join(missing)
    trigger = str(lora.get("trigger") or "").strip().rstrip(",").strip()
    if trigger and text.lower().startswith(trigger.lower()):
        rest = text[len(trigger):]
        boundary = not rest or rest[0] in " ,.;:"
        if boundary:
            head = text[: len(trigger)]
            tail = rest.lstrip(" ,.;:")
            return f"{head}, {addition}, {tail}" if tail else f"{head}, {addition}"
    return f"{addition}, {text}"


def _workflow_model_label(lora: dict | None = None, *, kind: str = "image") -> str:
    if kind == "video":
        return "Wan 2.2 Video (RunPod)"
    if kind == "reference":
        return "FLUX PuLID (RunPod)"
    base = str((lora or {}).get("base") or "sdxl").lower()
    if "z-image" in base or base == "z-image-turbo":
        return "Z-Image Turbo (RunPod)"
    return "SDXL CyberRealistic XL (RunPod)"


def _format_prompt_note(model_label: str, subject: str, prompts: list[str]) -> str:
    head = f"Input prompt ({model_label}" + (f" · {subject}" if subject else "") + "):"
    if len(prompts) == 1:
        return f"{head}\n{prompts[0]}"
    preview = [f"{idx}. {item}" for idx, item in enumerate(prompts[:10], start=1)]
    if len(prompts) > 10:
        preview.append(f"… (+{len(prompts) - 10} more prompts)")
    return head + "\n" + "\n".join(preview)


def image_workflow(lora: dict, prompt: str, *, seed: int = 1) -> dict:
    """ComfyUI graph for one still. Sophie uses SDXL; Greta uses Z-Image Turbo."""
    base = str(lora.get("base") or "sdxl").lower()
    filename = str(lora.get("filename") or "lora.safetensors")
    if "z-image" in base or base == "z-image-turbo":
        return {
            "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "z_image_turbo_bf16.safetensors", "weight_dtype": "default"}},
            "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen_3_4b.safetensors", "type": "lumina2", "device": "default"}},
            "3": {"class_type": "VAELoader", "inputs": {"vae_name": "ae.safetensors"}},
            "4": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": filename, "strength_model": 1.0}},
            "5": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["4", 0], "shift": 3.0}},
            "6": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
            "7": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["6", 0]}},
            "8": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 832, "height": 1216, "batch_size": 1}},
            "9": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": int(seed),
                    "steps": 10,
                    "cfg": 1.0,
                    "sampler_name": "res_multistep",
                    "scheduler": "simple",
                    "denoise": 1.0,
                    "model": ["5", 0],
                    "positive": ["6", 0],
                    "negative": ["7", 0],
                    "latent_image": ["8", 0],
                },
            },
            "10": {"class_type": "VAEDecode", "inputs": {"samples": ["9", 0], "vae": ["3", 0]}},
            "11": {"class_type": "SaveImage", "inputs": {"images": ["10", 0], "filename_prefix": "herdz-runpod"}},
        }
    checkpoint = "cyberrealisticXL_v100_fp16.safetensors"
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": checkpoint}},
        "2": {
            "class_type": "LoraLoader",
            "inputs": {
                "lora_name": filename,
                "strength_model": 0.9,
                "strength_clip": 0.9,
                "model": ["1", 0],
                "clip": ["1", 1],
            },
        },
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 1]}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": "blurry, deformed, bad anatomy, low quality, watermark", "clip": ["2", 1]}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 832, "height": 1216, "batch_size": 1}},
        "6": {
            "class_type": "KSampler",
            "inputs": {
                "seed": int(seed),
                "steps": 28,
                "cfg": 5.0,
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
        "8": {"class_type": "SaveImage", "inputs": {"images": ["7", 0], "filename_prefix": "herdz-runpod"}},
    }




FLUX_COMPATIBLE_SKIN_LORAS = {
    "amateurphoto-v6-forcu.safetensors",
    "Retrocom1_for_Flux.safetensors",
}
SDXL_COMPATIBLE_SKIN_LORAS = {
    "skin_realism_imperfections_xl.safetensors",
    "realistic_skin_face_pro_xl.safetensors",
    "detail_tweaker_xl.safetensors",
    "super_skin_detailer_xl.safetensors",
    "skin_texture_XL_v4.safetensors",
    "perfection_style_SDXL.safetensors",
}


def reference_image_workflow(
    image_name: str,
    prompt: str,
    *,
    seed: int = 1,
    weight: float = 0.85,
    skin_lora: str = "",
) -> dict:
    """Flux.1 Dev FP8 + PuLID v0.9.0 graph for identity-preserving generation from one reference photo."""
    graph = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "flux1-dev-fp8.safetensors", "weight_dtype": "fp8_e4m3fn"}},
        "2": {"class_type": "DualCLIPLoader", "inputs": {"clip_name1": "clip_l.safetensors", "clip_name2": "t5xxl_fp8_e4m3fn.safetensors", "type": "flux"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "ae.safetensors"}},
        "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "5": {"class_type": "PulidFluxModelLoader", "inputs": {"pulid_file": "pulid_flux_v0.9.0.safetensors"}},
        "6": {"class_type": "PulidFluxEvaClipLoader", "inputs": {}},
        "7": {"class_type": "PulidFluxInsightFaceLoader", "inputs": {"provider": "CUDA"}},
    }
    model_ref = ["1", 0]
    if skin_lora and skin_lora in FLUX_COMPATIBLE_SKIN_LORAS:
        graph["16"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": model_ref, "lora_name": skin_lora, "strength_model": 0.55}}
        model_ref = ["16", 0]
    graph.update({
        "8": {
            "class_type": "ApplyPulidFlux",
            "inputs": {
                "model": model_ref,
                "pulid_flux": ["5", 0],
                "eva_clip": ["6", 0],
                "face_analysis": ["7", 0],
                "image": ["4", 0],
                "weight": float(weight),
                "start_at": 0.0,
                "end_at": 1.0,
            },
        },
        "9": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
        "10": {"class_type": "FluxGuidance", "inputs": {"conditioning": ["9", 0], "guidance": 3.5}},
        "11": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["9", 0]}},
        "12": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 832, "height": 1216, "batch_size": 1}},
        "13": {
            "class_type": "KSampler",
            "inputs": {
                "seed": int(seed),
                "steps": 20,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["8", 0],
                "positive": ["10", 0],
                "negative": ["11", 0],
                "latent_image": ["12", 0],
            },
        },
        "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["3", 0]}},
        "15": {"class_type": "SaveImage", "inputs": {"images": ["14", 0], "filename_prefix": "herdz-pulid-ref"}},
    })
    return graph


def _post_upload_and_cleanup(home: Path, agent: str, local_path: Path, runpod_filename: str, *, opener, category: str, model_name: str, media_kind: str) -> dict:
    try:
        from hermes_swarm.runpod_drive import upload_media_to_drive
    except Exception:
        return {"ok": False, "status": "unavailable"}
    result = upload_media_to_drive(home, local_path, opener=opener, category=category, model_name=model_name, media_kind=media_kind)
    if result.get("ok") and result.get("file_id") and runpod_filename:
        safe_name = Path(runpod_filename).name
        if safe_name and "/" not in safe_name and ".." not in safe_name:
            try:
                ssh_exec(home, agent, f"rm -f /workspace/runpod-slim/ComfyUI/output/{safe_name}", opener=opener)
                result["runpod_cleaned"] = True
            except Exception:
                result["runpod_cleaned"] = False
    return result


def generate_reference_images(
    home: Path,
    agent: str,
    reference_image_path: str,
    prompts: list[str],
    *,
    opener,
    weight: float = 0.85,
    skin_lora: str = "",
    visual_qa: bool = True,
    max_retries: int = 2,
    base_url: str = "",
    pod_id: str = "",
    batch_id: str = "",
    offset: int = 0,
    total_count: int = 0,
    finalize_batch: bool = True,
    is_cancelled=None,
) -> dict:
    source = Path(reference_image_path)
    if not source.is_file():
        raise RunPodError("reference image not found")
    rows = [item.strip() for item in prompts if item and item.strip()]
    if not rows:
        raise RunPodError("a prompt is required")
    pod = pod_id or _pod_id(home, agent, opener=opener)
    root = base_url or comfy_base(pod)
    prepare_gpu_for_comfyui(home, agent, opener=opener, pod_id=pod)
    uploaded = _upload_image(opener, root, source)
    paths, markers, qa_reports, drive_reports = [], [], [], []
    batch = batch_id or uuid.uuid4().hex[:12]
    global_total = max(len(rows) + offset, int(total_count or 0))
    stamp = date.today().isoformat()
    folder = Path(home) / "media" / "runpod" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    model_label = _workflow_model_label(kind="reference")
    _record_sent_prompt(home, agent, _format_prompt_note(model_label, "Reference PuLID", rows))
    touch_activity(home, pod, running=True)
    try:
        for index, prompt in enumerate(rows, start=1):
            if callable(is_cancelled) and is_cancelled():
                raise BatchCancelledError("Run stopped by operator")
            g_idx = offset + index
            touch_activity(home, pod, running=True)
            best_data, best_filename, best_score = b"", "", -1
            last_qa = {"pass": True, "score": 7, "issues": [], "reason": "skipped"}
            attempts = (max_retries + 1) if visual_qa else 1
            for attempt in range(attempts):
                seed = g_idx * 1000 + attempt * 73 + int(time.time() % 97)
                _progress(home, agent, f"RunPod PuLID: generating {g_idx}/{global_total}", "running", stage="image", model="FLUX PuLID", done=g_idx - 1, total=global_total, batch=batch)
                graph = reference_image_workflow(uploaded, prompt, seed=seed, weight=weight, skin_lora=skin_lora)
                queued = _post(opener, root + "/prompt", "", {"prompt": graph})
                prompt_id = str(queued.get("prompt_id") or "")
                history = _wait_history(opener, root, prompt_id, tries=240, on_tick=lambda: touch_activity(home, pod, running=True))
                filename = _first_output(history, prompt_id, image=True)
                data = _get_bytes(opener, root + f"/view?filename={filename}&type=output")
                if visual_qa:
                    from hermes_swarm.visual_qa import inspect_image_bytes
                    qa = inspect_image_bytes(home, data, opener=opener)
                    last_qa = qa
                    if qa.get("score", 0) > best_score:
                        best_score, best_data, best_filename = qa.get("score", 0), data, filename
                    if qa.get("pass"):
                        break
                else:
                    best_data, best_filename = data, filename
                    break
            name = f"{uuid.uuid4().hex[:12]}.png"
            target = folder / name
            target.write_bytes(best_data)
            relative = f"runpod/{stamp}/{name}"
            remember_image(Path(home), relative, agent=agent, batch=batch)
            paths.append(str(target))
            markers.append(f"[[herdz-image:{relative}]]")
            qa_reports.append(last_qa)
            publish_chat(Path(home), agent, f"{markers[-1]}\nModel: {model_label}", kind="image", key=f"runpod:{batch}:{relative}")
            touch_activity(home, pod, running=True)
            drive_reports.append(_post_upload_and_cleanup(home, agent, target, best_filename, opener=opener, category="reference", model_name="", media_kind="image"))
        if finalize_batch:
            finalize_image_batch(home, agent, batch=batch, done=offset + len(paths), total=global_total, model_label=model_label, stopped=False, prefix="RunPod PuLID")
    except Exception:
        if finalize_batch:
            finalize_image_batch(home, agent, batch=batch, done=offset + len(paths), total=global_total, model_label=model_label, stopped=True, prefix="RunPod PuLID")
        raise
    finally:
        touch_activity(home, pod, running=False)
    text = f"{len(paths)} reference image." if len(paths) == 1 else f"{len(paths)} reference images."
    if len(paths) > 1:
        text += f"\n[[herdz-zip:batch={batch}&agent={agent}]]"
    text += "\n" + "\n".join(markers)
    return {"paths": paths, "batch": batch, "text": text, "qa": qa_reports, "drive": drive_reports, "model_label": model_label}


def video_workflow(image_name: str, prompt: str, *, seed: int = 1, length: int = 33, width: int = 480, height: int = 704) -> dict:
    """Wan 2.2 I2V 14B 4-step LightX2V graph. Source image must be uploaded to ComfyUI input."""
    neg = "blurry, static, overexposed, bad anatomy, deformed, extra limbs, low quality, watermark, text"
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "umt5_xxl_fp8_e4m3fn_scaled.safetensors", "type": "wan", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "wan_2.1_vae.safetensors"}},
        "4": {"class_type": "UNETLoader", "inputs": {"unet_name": "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors", "weight_dtype": "default"}},
        "5": {"class_type": "UNETLoader", "inputs": {"unet_name": "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors", "weight_dtype": "default"}},
        "6": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["4", 0], "lora_name": "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors", "strength_model": 1.0}},
        "7": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["5", 0], "lora_name": "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors", "strength_model": 1.0}},
        "8": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["6", 0], "shift": 5.0}},
        "9": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["7", 0], "shift": 5.0}},
        "10": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
        "11": {"class_type": "CLIPTextEncode", "inputs": {"text": neg, "clip": ["2", 0]}},
        "12": {
            "class_type": "WanImageToVideo",
            "inputs": {
                "positive": ["10", 0],
                "negative": ["11", 0],
                "vae": ["3", 0],
                "width": int(width),
                "height": int(height),
                "length": int(length),
                "batch_size": 1,
                "start_image": ["1", 0],
            },
        },
        "13": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["8", 0],
                "add_noise": "enable",
                "noise_seed": int(seed),
                "steps": 4,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": ["12", 0],
                "negative": ["12", 1],
                "latent_image": ["12", 2],
                "start_at_step": 0,
                "end_at_step": 2,
                "return_with_leftover_noise": "enable",
            },
        },
        "14": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["9", 0],
                "add_noise": "disable",
                "noise_seed": 0,
                "steps": 4,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": ["12", 0],
                "negative": ["12", 1],
                "latent_image": ["13", 0],
                "start_at_step": 2,
                "end_at_step": 4,
                "return_with_leftover_noise": "disable",
            },
        },
        "15": {"class_type": "VAEDecode", "inputs": {"samples": ["14", 0], "vae": ["3", 0]}},
        "16": {"class_type": "CreateVideo", "inputs": {"images": ["15", 0], "fps": 16.0}},
        "17": {"class_type": "SaveVideo", "inputs": {"video": ["16", 0], "filename_prefix": "herdz-video", "format": "auto", "codec": "auto"}},
    }


SINGLE_VIDEO_MAX_SECONDS = 6.0
CHAINED_VIDEO_MIN_SEGMENTS = 2
CHAINED_VIDEO_MAX_SEGMENTS = 15
CHAINED_VIDEO_MAX_SECONDS = 60.0
CHAINED_VIDEO_DEFAULT_SECONDS = 12.0
CHAINED_VIDEO_WORKFLOW_ID = "prompt-to-chained-video"


def plan_chained_segments(
    duration_seconds: float | int = 0,
    *,
    segment_prompts: list[str] | None = None,
) -> tuple[int, int, float]:
    """Return (segments, frames_per_segment, approx_seconds) for modular chained Wan 2.2 I2V.

    Follows the requested duration without silently shortening it. Raises RunPodError if the
    requested duration or segment count exceeds the safe single-run limit.
    Each segment uses 4k+1 frames (33..65) at 16 fps; each chained segment continues from the
    previous segment's last frame and drops the duplicate boundary frame.
    """
    clean_prompts = [str(p).strip() for p in (segment_prompts or []) if str(p).strip()]
    dur = float(duration_seconds or 0)
    if dur > CHAINED_VIDEO_MAX_SECONDS:
        raise RunPodError(
            f"Requested video duration ({dur:.1f}s) exceeds the safe single-run chained limit of "
            f"{CHAINED_VIDEO_MAX_SECONDS:.0f}s ({CHAINED_VIDEO_MAX_SEGMENTS} segments). "
            "Video was not shortened or generated."
        )
    if len(clean_prompts) > CHAINED_VIDEO_MAX_SEGMENTS:
        raise RunPodError(
            f"Requested {len(clean_prompts)} chained segments, exceeding the safe single-run limit of "
            f"{CHAINED_VIDEO_MAX_SEGMENTS} segments (~{CHAINED_VIDEO_MAX_SECONDS:.0f}s). "
            "Video was not shortened or generated."
        )
    if dur > 0:
        target = max(7.0, dur)
        segments = max(CHAINED_VIDEO_MIN_SEGMENTS, int(math.ceil(target / 4.0)))
        if segments > CHAINED_VIDEO_MAX_SEGMENTS:
            raise RunPodError(
                f"Requested video duration ({dur:.1f}s) requires {segments} segments, exceeding the safe "
                f"single-run limit of {CHAINED_VIDEO_MAX_SEGMENTS} segments (~{CHAINED_VIDEO_MAX_SECONDS:.0f}s). "
                "Video was not shortened or generated."
            )
        raw_step = (target * 16.0 - 1.0) / segments
        step = max(32, min(64, int(round(raw_step / 4.0)) * 4))
        frames_per_seg = step + 1
    elif len(clean_prompts) >= CHAINED_VIDEO_MIN_SEGMENTS:
        segments = len(clean_prompts)
        frames_per_seg = 65
    else:
        segments = 3
        frames_per_seg = 65
    total_frames = 1 + segments * (frames_per_seg - 1)
    approx_seconds = round(total_frames / 16.0, 2)
    return segments, frames_per_seg, approx_seconds


def chained_video_workflow(
    image_name: str,
    prompts: list[str] | str,
    *,
    segments: int = 3,
    segment_length: int = 65,
    seed: int = 1,
    width: int = 480,
    height: int = 704,
) -> dict:
    """Modular character-agnostic chained Wan 2.2 I2V graph (modeled on 'Long Chained Video.json').

    Loads the 14B Wan 2.2 models once, chains each segment from the previous segment's last frame
    via ImageFromBatch, trims the duplicate boundary frame, concatenates all segments via ImageBatch,
    and saves one combined MP4 video.
    """
    seg_count = max(CHAINED_VIDEO_MIN_SEGMENTS, min(CHAINED_VIDEO_MAX_SEGMENTS, int(segments)))
    seg_len = max(33, min(81, ((int(segment_length) - 1) // 4) * 4 + 1))
    if isinstance(prompts, str):
        prompt_list = [prompts.strip() or "subtle natural movement, cinematic lighting"]
    else:
        prompt_list = [str(p).strip() for p in prompts if str(p).strip()] or ["subtle natural movement, cinematic lighting"]
    neg = "blurry, static, overexposed, bad anatomy, deformed, extra limbs, low quality, watermark, text"
    graph: dict = {
        "1": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "umt5_xxl_fp8_e4m3fn_scaled.safetensors", "type": "wan", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "wan_2.1_vae.safetensors"}},
        "4": {"class_type": "UNETLoader", "inputs": {"unet_name": "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors", "weight_dtype": "default"}},
        "5": {"class_type": "UNETLoader", "inputs": {"unet_name": "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors", "weight_dtype": "default"}},
        "6": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["4", 0], "lora_name": "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors", "strength_model": 1.0}},
        "7": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["5", 0], "lora_name": "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors", "strength_model": 1.0}},
        "8": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["6", 0], "shift": 5.0}},
        "9": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["7", 0], "shift": 5.0}},
        "11": {"class_type": "CLIPTextEncode", "inputs": {"text": neg, "clip": ["2", 0]}},
    }
    nid = 20
    start_image_ref = ["1", 0]
    accum_ref = None
    for idx in range(seg_count):
        seg_prompt = prompt_list[min(idx, len(prompt_list) - 1)]
        pos_id = str(nid); nid += 1
        i2v_id = str(nid); nid += 1
        k_high_id = str(nid); nid += 1
        k_low_id = str(nid); nid += 1
        dec_id = str(nid); nid += 1
        graph[pos_id] = {"class_type": "CLIPTextEncode", "inputs": {"text": seg_prompt, "clip": ["2", 0]}}
        graph[i2v_id] = {
            "class_type": "WanImageToVideo",
            "inputs": {
                "positive": [pos_id, 0],
                "negative": ["11", 0],
                "vae": ["3", 0],
                "width": int(width),
                "height": int(height),
                "length": int(seg_len),
                "batch_size": 1,
                "start_image": start_image_ref,
            },
        }
        graph[k_high_id] = {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["8", 0],
                "add_noise": "enable",
                "noise_seed": int(seed) + idx * 997,
                "steps": 4,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": [i2v_id, 0],
                "negative": [i2v_id, 1],
                "latent_image": [i2v_id, 2],
                "start_at_step": 0,
                "end_at_step": 2,
                "return_with_leftover_noise": "enable",
            },
        }
        graph[k_low_id] = {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["9", 0],
                "add_noise": "disable",
                "noise_seed": 0,
                "steps": 4,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": [i2v_id, 0],
                "negative": [i2v_id, 1],
                "latent_image": [k_high_id, 0],
                "start_at_step": 2,
                "end_at_step": 4,
                "return_with_leftover_noise": "disable",
            },
        }
        graph[dec_id] = {"class_type": "VAEDecode", "inputs": {"samples": [k_low_id, 0], "vae": ["3", 0]}}
        if idx < seg_count - 1:
            last_frame_id = str(nid); nid += 1
            graph[last_frame_id] = {
                "class_type": "ImageFromBatch",
                "inputs": {"image": [dec_id, 0], "batch_index": int(seg_len - 1), "length": 1},
            }
            start_image_ref = [last_frame_id, 0]
        if idx == 0:
            accum_ref = [dec_id, 0]
        else:
            trim_id = str(nid); nid += 1
            batch_id = str(nid); nid += 1
            graph[trim_id] = {
                "class_type": "ImageFromBatch",
                "inputs": {"image": [dec_id, 0], "batch_index": 1, "length": int(seg_len - 1)},
            }
            graph[batch_id] = {
                "class_type": "ImageBatch",
                "inputs": {"image1": accum_ref, "image2": [trim_id, 0]},
            }
            accum_ref = [batch_id, 0]
    create_id = str(nid); nid += 1
    save_id = str(nid)
    graph[create_id] = {"class_type": "CreateVideo", "inputs": {"images": accum_ref, "fps": 16.0}}
    graph[save_id] = {
        "class_type": "SaveVideo",
        "inputs": {"video": [create_id, 0], "filename_prefix": "herdz-video-chained", "format": "auto", "codec": "auto"},
    }
    return graph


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
    gpu_id = (gpu.get("displayName") or gpu.get("id")) if isinstance(gpu, dict) else gpu
    machine = payload.get("machine") if isinstance(payload.get("machine"), dict) else {}
    return {
        "id": pod,
        "status": str(payload.get("status") or payload.get("desiredStatus") or ""),
        "gpu": str(gpu_id or payload.get("gpuTypeId") or machine.get("gpuDisplayName") or runtime.get("gpu") or ""),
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
    skin_lora: str = "",
    visual_qa: bool = False,
    max_retries: int = 2,
    base_url: str = "",
    pod_id: str = "",
    then_video: bool = False,
    batch_id: str = "",
    offset: int = 0,
    total_count: int = 0,
    finalize_batch: bool = True,
    is_cancelled=None,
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
    batch = batch_id or uuid.uuid4().hex[:12]
    stamp = date.today().isoformat()
    folder = Path(home) / "media" / "runpod" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    effective_rows = [_normalize_prompt_for_lora(lora, item) for item in rows]
    global_total = max(len(effective_rows) + offset, int(total_count or 0))
    model_label = _workflow_model_label(lora, kind="image")
    subject = str(lora.get("name") or lora_name or "")
    _record_sent_prompt(home, agent, _format_prompt_note(model_label, subject, effective_rows))
    if not then_video and not batch_id and offset == 0:
        generation_started(agent, new=True)
    prepare_gpu_for_comfyui(home, agent, opener=opener, pod_id=pod)
    touch_activity(home, pod, running=True)
    try:
        for index, prompt in enumerate(effective_rows, start=1):
            if callable(is_cancelled) and is_cancelled():
                raise BatchCancelledError("Run stopped by operator")
            g_idx = offset + index
            touch_activity(home, pod, running=True)
            _progress(home, agent, f"RunPod: generating {g_idx}/{global_total}", "running", stage="image", model=model_label.replace(" (RunPod)", ""), done=g_idx - 1, total=global_total, batch=batch)
            best_data, best_filename, best_score = b"", "", -1
            attempts = (max_retries + 1) if visual_qa else 1
            for attempt in range(attempts):
                seed_val = g_idx if attempt == 0 else (g_idx * 100 + attempt * 37)
                graph = image_workflow(lora, prompt, seed=seed_val)
                queued = _post(opener, root + "/prompt", "", {"prompt": graph})
                prompt_id = str(queued.get("prompt_id") or "")
                history = _wait_history(opener, root, prompt_id, on_tick=_heartbeat(home, agent, pod, f"RunPod: generating {g_idx}/{global_total}", stage="image", model=model_label.replace(" (RunPod)", "")))
                filename = _first_output(history, prompt_id, image=True)
                data = _get_bytes(opener, root + f"/view?filename={filename}&type=output")
                if visual_qa:
                    from hermes_swarm.visual_qa import inspect_image_bytes
                    qa = inspect_image_bytes(home, data, opener=opener)
                    if qa.get("score", 0) > best_score:
                        best_score, best_data, best_filename = qa.get("score", 0), data, filename
                    if qa.get("pass"):
                        break
                else:
                    best_data, best_filename = data, filename
                    break
            name = f"{uuid.uuid4().hex[:12]}.png"
            target = folder / name
            target.write_bytes(best_data)
            relative = f"runpod/{stamp}/{name}"
            remember_image(Path(home), relative, agent=agent, batch=batch)
            paths.append(str(target))
            markers.append(f"[[herdz-image:{relative}]]")
            publish_chat(Path(home), agent, f"{markers[-1]}\nModel: {model_label}", kind="image", key=f"runpod:{batch}:{relative}")
            touch_activity(home, pod, running=True)
            _post_upload_and_cleanup(home, agent, target, best_filename, opener=opener, category="models", model_name=str(lora.get("name") or lora_name), media_kind="image")
        if then_video:
            _progress(home, agent, "RunPod Wan 2.2: generating video...", "running", stage="video", model="Wan 2.2", batch=batch)
        elif finalize_batch:
            finalize_image_batch(home, agent, batch=batch, done=offset + len(paths), total=global_total, model_label=model_label, stopped=False, prefix="RunPod")
    except Exception:
        if finalize_batch:
            finalize_image_batch(home, agent, batch=batch, done=offset + len(paths), total=global_total, model_label=model_label, stopped=True, prefix="RunPod")
        raise
    finally:
        touch_activity(home, pod, running=False)
    text = f"{len(paths)} image." if len(paths) == 1 else f"{len(paths)} images."
    if len(paths) > 1:
        text += f"\n[[herdz-zip:batch={batch}&agent={agent}]]"
    text += "\n" + "\n".join(markers)
    return {"paths": paths, "batch": batch, "text": text, "model_label": model_label}


def generate_video(home: Path, agent: str, image_path: str, prompt: str, *, opener, base_url: str = "", pod_id: str = "", duration_seconds: float | int = 0) -> dict:
    source = Path(image_path)
    if not source.is_file():
        raise RunPodError("source image not found")
    pod = pod_id or _pod_id(home, agent, opener=opener)
    root = base_url or comfy_base(pod)
    prepare_gpu_for_comfyui(home, agent, opener=opener, pod_id=pod)
    model_label = _workflow_model_label(kind="video")
    vid_key = uuid.uuid4().hex[:12]
    _record_sent_prompt(home, agent, _format_prompt_note(model_label, "Video", [prompt]))
    touch_activity(home, pod, running=True)
    try:
        _progress(home, agent, "RunPod Wan 2.2: generating video...", "running", stage="video", model="Wan 2.2")
        uploaded = _upload_image(opener, root, source)
        length = 33
        if duration_seconds and float(duration_seconds) > 0:
            secs = max(2.0, min(6.0, float(duration_seconds)))
            length = max(33, min(97, ((int(round(secs * 16)) // 4) * 4) + 1))
        graph = video_workflow(uploaded, prompt, length=length)
        queued = _post(opener, root + "/prompt", "", {"prompt": graph})
        prompt_id = str(queued.get("prompt_id") or "")
        wait_tries = 480 if length > 49 else 240
        HEARTBEAT_LABEL = "RunPod Wan 2.2: generating video..."
        history = _wait_history(opener, root, prompt_id, tries=wait_tries, on_tick=_heartbeat(home, agent, pod, HEARTBEAT_LABEL, stage="video", model="Wan 2.2"))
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
        try:
            from hermes_swarm.runpod_drive import upload_media_to_drive

            upload_media_to_drive(
                Path(home),
                folder / name,
                opener=opener,
                category="other",
                model_name="",
                media_kind="video",
            )
        except Exception:
            pass
        relative = f"runpod/{stamp}/{name}"
        remember_image(Path(home), relative, agent=agent)
        marker = f"[[herdz-video:{relative}]]" if suffix != ".webp" else f"[[herdz-image:{relative}]]"
        publish_chat(Path(home), agent, f"{marker}\nModel: {model_label}", kind="video" if suffix != ".webp" else "image", key=f"runpod:video:{relative}")
        _progress(home, agent, "RunPod Wan 2.2: video done", "done", stage="video", model="Wan 2.2")
        return {"path": str(folder / name), "text": f"1 video.\nModel: {model_label}\n{marker}"}
    except Exception:
        _progress(home, agent, "RunPod Wan 2.2: video stopped", "stopped", stage="video", model="Wan 2.2")
        raise
    finally:
        touch_activity(home, pod, running=False)



def generate_chained_video(
    home: Path,
    agent: str,
    image_path: str,
    prompt: str,
    *,
    opener,
    base_url: str = "",
    pod_id: str = "",
    duration_seconds: float | int = 0,
    segment_prompts: list[str] | None = None,
    seed: int = 1,
) -> dict:
    """Generate a longer video by chaining Wan 2.2 I2V segments through each segment's last frame."""
    source = Path(image_path)
    if not source.is_file():
        raise RunPodError("source image not found")
    pod = pod_id or _pod_id(home, agent, opener=opener)
    root = base_url or comfy_base(pod)
    prepare_gpu_for_comfyui(home, agent, opener=opener, pod_id=pod)
    segments, seg_length, approx_seconds = plan_chained_segments(duration_seconds, segment_prompts=segment_prompts)
    total_frames = 1 + segments * (seg_length - 1)
    prompts_for_graph = [str(p).strip() for p in (segment_prompts or []) if str(p).strip()]
    if not prompts_for_graph:
        prompts_for_graph = [(prompt or "").strip() or "subtle natural movement, cinematic lighting"]
    model_label = _workflow_model_label(kind="video")
    vid_key = uuid.uuid4().hex[:12]
    _record_sent_prompt(home, agent, _format_prompt_note(model_label, f"Chained Video ({segments}x{seg_length}f, ~{approx_seconds:.1f}s)", prompts_for_graph))
    touch_activity(home, pod, running=True)
    try:
        _progress(home, agent, f"RunPod Wan 2.2: generating video... (chained, {segments} segments, ~{approx_seconds:.0f}s)", "running", stage="video", model="Wan 2.2", done=0, total=segments)
        uploaded = _upload_image(opener, root, source)
        graph = chained_video_workflow(
            uploaded,
            prompts_for_graph,
            segments=segments,
            segment_length=seg_length,
            seed=seed,
        )
        queued = _post(opener, root + "/prompt", "", {"prompt": graph})
        prompt_id = str(queued.get("prompt_id") or "")
        wait_tries = max(600, segments * 240)
        HEARTBEAT_LABEL = f"RunPod Wan 2.2: generating video... (chained, {segments} segments, ~{approx_seconds:.0f}s)"
        history = _wait_history(opener, root, prompt_id, tries=wait_tries, on_tick=_heartbeat(home, agent, pod, HEARTBEAT_LABEL, stage="video", model="Wan 2.2"))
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
        try:
            from hermes_swarm.runpod_drive import upload_media_to_drive

            upload_media_to_drive(
                Path(home),
                folder / name,
                opener=opener,
                category="other",
                model_name="",
                media_kind="video",
            )
        except Exception:
            pass
        relative = f"runpod/{stamp}/{name}"
        remember_image(Path(home), relative, agent=agent)
        marker = f"[[herdz-video:{relative}]]" if suffix != ".webp" else f"[[herdz-image:{relative}]]"
        publish_chat(
            Path(home),
            agent,
            f"{marker}\nModel: {model_label} (chained {segments} segments, {total_frames} frames, ~{approx_seconds:.1f}s)",
            kind="video" if suffix != ".webp" else "image",
            key=f"runpod:video:{relative}",
        )
        _progress(home, agent, "RunPod Wan 2.2: chained video done", "done", stage="video", model="Wan 2.2")
        return {
            "path": str(folder / name),
            "text": f"1 chained video ({segments} segments, {total_frames} frames, ~{approx_seconds:.1f}s).\nModel: {model_label}\n{marker}",
            "segments": segments,
            "segment_length": seg_length,
            "total_frames": total_frames,
            "approx_seconds": approx_seconds,
        }
    except Exception:
        _progress(home, agent, "RunPod Wan 2.2: chained video stopped", "stopped", stage="video", model="Wan 2.2")
        raise
    finally:
        touch_activity(home, pod, running=False)


def list_comfy_workflows(home: Path, agent: str, *, opener, base_url: str = "", pod_id: str = "") -> list[str]:
    """List saved ComfyUI workflow filenames on the active RunPod pod."""
    pod = pod_id or _pod_id(home, agent, opener=opener)
    root = base_url or comfy_base(pod)
    req = Request(root + "/api/userdata?dir=workflows&recurse=true", headers={"User-Agent": "HERDZ"}, method="GET")
    try:
        with opener(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        raise RunPodError(f"failed to list ComfyUI workflows: {str(exc)[:200]}") from None
    if isinstance(data, list):
        return sorted(str(x) for x in data if str(x).strip())
    return []


def save_comfy_workflow(
    home: Path,
    agent: str,
    name: str,
    workflow: dict,
    *,
    opener,
    base_url: str = "",
    pod_id: str = "",
    overwrite: bool = True,
) -> dict:
    """Save a modular ComfyUI workflow JSON under workflows/ on the active RunPod pod."""
    raw = (name or "").strip().replace("\\", "/")
    clean = Path(raw).name.strip()
    if not clean or clean in {".", ".."} or "/" in clean or ".." in clean:
        raise RunPodError("invalid workflow name")
    if not clean.lower().endswith(".json"):
        clean = clean + ".json"
    if not isinstance(workflow, dict) or not workflow:
        raise RunPodError("workflow must be a non-empty JSON object")
    pod = pod_id or _pod_id(home, agent, opener=opener)
    root = base_url or comfy_base(pod)
    rel = f"workflows/{clean}"
    url = f"{root}/api/userdata/{quote(rel, safe='')}?overwrite={'true' if overwrite else 'false'}"
    body = json.dumps(workflow, ensure_ascii=False, indent=2).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "HERDZ"}, method="POST")
    try:
        with opener(req, timeout=30) as resp:
            status = getattr(resp, "status", 200)
            resp.read()
    except Exception as exc:
        raise RunPodError(f"failed to save ComfyUI workflow '{clean}': {str(exc)[:200]}") from None
    return {"ok": True, "name": clean, "path": rel, "status": int(status)}


PROMPT_TO_VIDEO_WORKFLOW_ID = "prompt-to-image-to-video"


def generate_video_from_prompt(
    home: Path,
    agent: str,
    image_prompt: str,
    motion_prompt: str = "",
    *,
    opener,
    lora_name: str = "greta",
    duration_seconds: float | int = 0,
    reference_image_path: str = "",
    chained: bool = False,
    segment_prompts: list[str] | None = None,
) -> dict:
    """Ready workflows 'prompt-to-image-to-video' (2-6s) and 'prompt-to-chained-video' (>6s or chained=True).

    Stage 1: generate the source image from the prompt with the character workflow
             (Nerd Greta: Z-Image Turbo + nerd_greta LoRA; Sophie Bennet: SDXL + Sophie LoRA;
             reference photo: Flux Dev + PuLID).
    Stage 2: only if stage 1 produced an image, animate THAT image with Wan 2.2 image-to-video
             (single segment for <=6s, or chained last-frame-to-next-segment graph for longer videos).
    Returns {"ok", "stage", "image_path", "video_path", "text", "error", "chained", "segments", "approx_seconds"}.
    """
    prompt = (image_prompt or "").strip()
    dur = float(duration_seconds or 0)
    use_chained = bool(chained or dur > SINGLE_VIDEO_MAX_SECONDS or (segment_prompts and len(segment_prompts) >= 2))
    if not prompt:
        return {
            "ok": False, "stage": "image", "image_path": "", "video_path": "",
            "text": "", "error": "a prompt is required", "chained": use_chained, "segments": 0, "approx_seconds": 0.0,
        }
    try:
        generation_started(agent, new=True)
        _progress(home, agent, "RunPod: preparing source image", "running", stage="image")
        if reference_image_path:
            img_res = generate_reference_images(home, agent, reference_image_path, [prompt], opener=opener)
        else:
            img_res = generate_images(home, agent, [prompt], opener=opener, lora_name=lora_name or "greta", visual_qa=False, then_video=True)
    except Exception as exc:
        return {
            "ok": False, "stage": "image", "image_path": "", "video_path": "",
            "text": "", "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            "chained": use_chained, "segments": 0, "approx_seconds": 0.0,
        }
    paths = [str(p) for p in (img_res.get("paths") or []) if str(p)]
    if not paths or not Path(paths[-1]).is_file():
        return {
            "ok": False, "stage": "image", "image_path": "", "video_path": "",
            "text": str(img_res.get("text") or ""),
            "error": str(img_res.get("text") or "no image returned")[:300],
            "chained": use_chained, "segments": 0, "approx_seconds": 0.0,
        }
    image_path = paths[-1]
    motion = (motion_prompt or "").strip() or prompt
    try:
        if use_chained:
            vid_res = generate_chained_video(
                home,
                agent,
                image_path,
                motion,
                opener=opener,
                duration_seconds=dur if dur > SINGLE_VIDEO_MAX_SECONDS else CHAINED_VIDEO_DEFAULT_SECONDS,
                segment_prompts=segment_prompts,
            )
        else:
            vid_res = generate_video(home, agent, image_path, motion, opener=opener, duration_seconds=dur)
    except Exception as exc:
        return {
            "ok": False, "stage": "video", "image_path": image_path, "video_path": "",
            "text": "", "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            "chained": use_chained, "segments": 0, "approx_seconds": 0.0,
        }
    text = str(vid_res.get("text") or "")
    video_path = str(vid_res.get("path") or "")
    ok = "[[herdz-video:" in text and bool(video_path) and Path(video_path).is_file()
    return {
        "ok": ok,
        "stage": "video",
        "image_path": image_path,
        "video_path": video_path,
        "text": text,
        "error": "" if ok else (text[:300] or "no video returned"),
        "chained": use_chained,
        "segments": int(vid_res.get("segments") or (1 if ok else 0)),
        "approx_seconds": float(vid_res.get("approx_seconds") or 0.0),
    }


KEEP_FILE = "runpod-keep-running.json"


def _keep_path(home: Path) -> Path:
    return Path(home) / "swarm-bot" / KEEP_FILE


def keep_running_state(home: Path) -> dict:
    """Read the keep-running lock. Missing or unreadable file means the lock is off."""
    path = _keep_path(home)
    if not path.is_file():
        return {"keep_running": False, "updated_at": 0, "updated_by": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"keep_running": False, "updated_at": 0, "updated_by": ""}
    if not isinstance(data, dict):
        return {"keep_running": False, "updated_at": 0, "updated_by": ""}
    return {
        "keep_running": bool(data.get("keep_running")),
        "updated_at": float(data.get("updated_at") or 0),
        "updated_by": str(data.get("updated_by") or ""),
    }


def keep_running_enabled(home: Path) -> bool:
    return bool(keep_running_state(home).get("keep_running"))


def set_keep_running(home: Path, enabled: bool, *, by: str = "panel", now: float | None = None) -> dict:
    """Turn the keep-running lock on or off. Never starts or stops the pod."""
    path = _keep_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "keep_running": bool(enabled),
        "updated_at": float(now if now is not None else time.time()),
        "updated_by": str(by or "panel")[:40],
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    tmp.replace(path)
    return data


def touch_activity(home: Path, pod_id: str, *, running: bool = False, now: float | None = None) -> None:
    path = Path(home) / "swarm-bot" / "runpod-activity.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _activity(home)
    data[pod_id or "default"] = {"at": float(now if now is not None else time.time()), "running": bool(running)}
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
    if keep_running_enabled(home):
        return stopped
    data = _activity(home)
    changed = False
    for pod, row in list(data.items()):
        if not isinstance(row, dict):
            continue
        at = float(row.get("at") or 0)
        age = stamp - at
        if row.get("running"):
            stale_limit = max(60, int(idle_minutes) * 2) * 60
            if age < stale_limit:
                continue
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


def _wait_history(opener, root: str, prompt_id: str, *, tries: int = 180, on_tick=None) -> dict:
    if not prompt_id:
        raise RunPodError("ComfyUI did not return a job id")
    for idx in range(tries):
        if on_tick is not None and idx > 0 and idx % 15 == 0:
            try:
                on_tick()
            except Exception:
                pass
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
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request(url, headers=headers, method="GET")
    raw = _read(opener, request, key)
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except json.JSONDecodeError as exc:
        raise RunPodError("RunPod returned no JSON") from exc
    return payload if isinstance(payload, dict) else {}




def _upload_image(opener, root: str, path: Path) -> str:
    boundary = "----HerdzBoundary" + uuid.uuid4().hex
    raw_bytes = path.read_bytes()
    head = (
        f"--{boundary}\r\n"
        f"Content-Disposition: form-data; name=\"image\"; filename=\"{path.name}\"\r\n"
        f"Content-Type: image/png\r\n\r\n"
    ).encode("utf-8")
    tail = (
        f"\r\n--{boundary}\r\n"
        f"Content-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue"
        f"\r\n--{boundary}--\r\n"
    ).encode("utf-8")
    req = Request(
        root + "/upload/image",
        data=head + raw_bytes + tail,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "Mozilla/5.0",
        },
        method="POST",
    )
    raw = _read(opener, req, "")
    try:
        info = json.loads(raw.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        info = {}
    return str(info.get("name") or path.name)


def _get_bytes(opener, url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="GET")
    return _read(opener, request, "")


def _post(opener, url: str, key: str, body: dict) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0"}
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


def _error_body_text(body: bytes, key: str) -> str:
    """Pull RunPod's own error message out of an error response body."""
    text = (body or b"").decode("utf-8", "replace").strip()
    if not text:
        return ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    parts: list[str] = []
    if isinstance(payload, dict):
        for field in ("error", "message", "detail"):
            value = payload.get(field)
            if isinstance(value, dict):
                value = value.get("message") or value.get("detail") or value.get("error")
            if isinstance(value, str) and value.strip() and value.strip() not in parts:
                parts.append(value.strip())
        errors = payload.get("errors")
        if isinstance(errors, list):
            for item in errors[:5]:
                item_text = item if isinstance(item, str) else (item.get("message") if isinstance(item, dict) else "")
                if isinstance(item_text, str) and item_text.strip() and item_text.strip() not in parts:
                    parts.append(item_text.strip())
        title = payload.get("title")
        if not parts and isinstance(title, str) and title.strip():
            parts.append(title.strip())
        text = " | ".join(parts)
    elif isinstance(payload, list):
        text = " | ".join(str(item) for item in payload[:5])
    elif payload is None and text.startswith("<"):
        text = ""
    text = re.sub(r"\s+", " ", text).strip()
    if key and key in text:
        text = text.replace(key, "[redacted]")
    return text[:400]


def _http_error_detail(code: int, reason: str, body: bytes, key: str) -> str:
    message = _error_body_text(body, key)
    reason = str(reason or "").strip()
    if key and key in reason:
        reason = ""
    head = f"HTTP {int(code)}" + (f" {reason}" if reason else "")
    return f"{head}: {message}" if message else head


def _read(opener, request: Request, key: str) -> bytes:
    import urllib.error

    try:
        with opener(request, timeout=60) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read() or b""
        except Exception:
            body = b""
        detail = _http_error_detail(exc.code, getattr(exc, "reason", ""), body, key)
        raise RunPodError(detail[:500] or "RunPod request failed") from None
    except Exception as exc:
        detail = str(exc)
        code = getattr(exc, "code", None)
        if isinstance(code, int) and not isinstance(exc, RunPodError):
            try:
                body = exc.read() or b""
            except Exception:
                body = b""
            if body:
                detail = _http_error_detail(code, getattr(exc, "reason", ""), body, key)
        if key and key in detail:
            detail = "request failed"
        raise RunPodError(detail[:500] or "RunPod request failed") from None
    if status >= 400:
        raise RunPodError(_http_error_detail(status, "", raw, key)[:500] or "RunPod request failed")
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
