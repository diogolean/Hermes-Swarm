#!/usr/bin/env python3
"""Qwen-Image-Edit-2511 reference-photo generation on the active HERDZ RunPod ComfyUI pod.

Usage (from the HERDZ VPS):
  python3 scripts/qwen_image_edit.py --ref <image> --prompt "<scene>" \
      [--count N] [--mode fast|quality] [--seed S] [--width W --height H] [--out-dir DIR] [--pod POD_ID] [--no-drive]
  [--nsfw] [--nsfw-strength 0.9]

Modes:
  fast    (default) Lightning 4-step LoRA, 4 steps, CFG 1   (~8-10 s per 1024px image on RTX PRO 4500 32 GB)
  quality           no Lightning LoRA, 20 steps, CFG 4      (~60-70 s per image)

Output size:
  default           keeps the reference photo aspect ratio (~1 MP, longest side <= ~1024-1500 px), never stretched
  --width/--height  exact output size (latent); the reference is still used only as identity/conditioning
  --width W  or  --height H alone: the other side follows the reference aspect ratio

By default results are saved like the other RunPod generators:
  /srv/hermes/media/runpod/<YYYY-MM-DD>/<12 hex>.png, indexed in media/index.jsonl, published to the
  RunPod Expert live chat, and uploaded to Google Drive (RunPod/Assets/Reference). Use --out-dir to write
  elsewhere (then nothing is indexed, published or uploaded to Drive).

Prints one "OUTPUT: <path>" line per image, then "ELAPSED: <seconds>s" and the [[herdz-image:...]] markers.
Apache 2.0 models only: qwen_image_edit_2511_fp8mixed, qwen_2.5_vl_7b_fp8_scaled, qwen_image_vae,
Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from urllib.request import Request, urlopen

def _src_dir() -> str:
    env = os.environ.get("HERDZ_SRC", "").strip()
    if env:
        return env
    here = Path(__file__).resolve()
    candidates = [
        here.parents[1] / "src",
        Path.home() / "hermes-deploy" / "src",
    ]
    for cand in candidates:
        if cand.is_dir():
            return str(cand)
    return str(candidates[0])


SRC = _src_dir()
if SRC not in sys.path:
    sys.path.insert(0, SRC)

AGENT = "runpod-expert"
DEFAULT_HOME = "/srv/hermes"
UNET = "qwen_image_edit_2511_fp8mixed.safetensors"
CLIP = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
VAE = "qwen_image_vae.safetensors"
LIGHTNING = "Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors"
# MCNL v1 Multi-Concept NSFW LoRA for Qwen-Image-Edit-2511 (trigger word: nsfw). Stacked after Lightning.
NSFW_LORA = "qwen-image-edit-2511-mcnl-nsfw-v1.safetensors"
DEFAULT_NSFW_STRENGTH = 0.9
QUALITY_NEGATIVE = "plastic skin, airbrushed, waxy, oversmoothed, CGI, cartoon, deformed"
SINGLE_FRAME_NEGATIVE = "collage, triptych, diptych, split screen, grid, multiple panels, side by side, duplicate person, border, frame"
MODES = {
    "fast": {"steps": 4, "cfg": 1.0, "lightning": True, "label": "Qwen-Image-Edit-2511 Fast (4 steps)"},
    "quality": {"steps": 20, "cfg": 4.0, "lightning": False, "label": "Qwen-Image-Edit-2511 Quality (20 steps)"},
}


def _round16(value: float) -> int:
    return max(256, int(round(value / 16.0)) * 16)


def _ref_size(path: Path) -> tuple[int, int]:
    try:
        from PIL import Image, ImageOps

        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            return int(im.size[0]), int(im.size[1])
    except Exception:
        return 0, 0


def build_graph(
    image_name: str,
    prompt: str,
    *,
    seed: int,
    mode: str = "fast",
    width: int = 0,
    height: int = 0,
    negative: str = "",
    prefix: str = "herdz-qwen-edit",
    nsfw: bool = False,
    nsfw_strength: float = DEFAULT_NSFW_STRENGTH,
) -> dict:
    """Proven ComfyUI API graph (same node ids as the validated wf_lightning.json).

    nsfw=True chains the MCNL NSFW LoRA (node 18) after the Lightning LoRA (fast) or directly on the
    sampled model (quality). nsfw=False leaves the graph exactly as before.
    """
    cfg = MODES[mode]
    graph: dict = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP, "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "5": {"class_type": "FluxKontextImageScale", "inputs": {"image": ["4", 0]}},
        "6": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["1", 0], "shift": 3.1}},
        "7": {"class_type": "CFGNorm", "inputs": {"model": ["6", 0], "strength": 1.0, "pre_cfg": False}},
    }
    model_ref = ["7", 0]
    if cfg["lightning"]:
        graph["8"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": ["7", 0], "lora_name": LIGHTNING, "strength_model": 1.0},
        }
        model_ref = ["8", 0]
    if nsfw:
        graph["18"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": list(model_ref), "lora_name": NSFW_LORA, "strength_model": float(nsfw_strength)},
        }
        model_ref = ["18", 0]
    base_neg = negative if negative else ("" if cfg["lightning"] else QUALITY_NEGATIVE)
    neg = f"{base_neg}, {SINGLE_FRAME_NEGATIVE}" if base_neg else SINGLE_FRAME_NEGATIVE
    graph.update({
        "9": {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {"clip": ["2", 0], "prompt": prompt, "vae": ["3", 0], "image1": ["5", 0]}},
        "10": {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {"clip": ["2", 0], "prompt": neg, "vae": ["3", 0], "image1": ["5", 0]}},
        "11": {"class_type": "FluxKontextMultiReferenceLatentMethod", "inputs": {"conditioning": ["9", 0], "reference_latents_method": "index_timestep_zero"}},
        "12": {"class_type": "FluxKontextMultiReferenceLatentMethod", "inputs": {"conditioning": ["10", 0], "reference_latents_method": "index_timestep_zero"}},
    })
    if width and height:
        latent = ["17", 0]
        graph["17"] = {"class_type": "EmptySD3LatentImage", "inputs": {"width": int(width), "height": int(height), "batch_size": 1}}
    else:
        latent = ["13", 0]
        graph["13"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["5", 0], "vae": ["3", 0]}}
    graph.update({
        "14": {
            "class_type": "KSampler",
            "inputs": {
                "model": model_ref,
                "seed": int(seed),
                "steps": int(cfg["steps"]),
                "cfg": float(cfg["cfg"]),
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": ["11", 0],
                "negative": ["12", 0],
                "latent_image": latent,
                "denoise": 1.0,
            },
        },
        "15": {"class_type": "VAEDecode", "inputs": {"samples": ["14", 0], "vae": ["3", 0]}},
        "16": {"class_type": "SaveImage", "inputs": {"images": ["15", 0], "filename_prefix": prefix}},
    })
    return graph


def with_nsfw_trigger(prompt: str) -> str:
    """Prefix the MCNL trigger word 'nsfw' unless the prompt already contains it."""
    import re

    text = (prompt or "").strip()
    if re.search(r"\bnsfw\b", text, re.IGNORECASE):
        return text
    return f"nsfw, {text}" if text else "nsfw"


def resolve_size(ref: Path, width: int, height: int) -> tuple[int, int]:
    """(0, 0) means: follow the reference aspect ratio (VAEEncode of the scaled reference)."""
    if not width and not height:
        return 0, 0
    rw, rh = _ref_size(ref)
    if width and height:
        return _round16(width), _round16(height)
    if width:
        return _round16(width), _round16(width * rh / rw) if rw and rh else _round16(width)
    return _round16(height * rw / rh) if rw and rh else _round16(height), _round16(height)


def png_size(data: bytes) -> tuple[int, int]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    return 0, 0


def _owner_like(folder: Path, target: Path) -> None:
    try:
        st = folder.stat()
        os.chown(target, st.st_uid, st.st_gid)
    except Exception:
        pass


def generate_qwen_edit(
    home: Path,
    agent: str,
    ref_path: str,
    prompts: list[str],
    *,
    opener=urlopen,
    mode: str = "fast",
    seed: int | None = None,
    width: int = 0,
    height: int = 0,
    negative: str = "",
    out_dir: str = "",
    pod_id: str = "",
    drive: bool = True,
    publish: bool = True,
    is_cancelled=None,
    nsfw: bool = False,
    nsfw_strength: float = DEFAULT_NSFW_STRENGTH,
) -> dict:
    from hermes_swarm import runpod_gen as rg

    mode = (mode or "fast").strip().lower()
    if mode not in MODES:
        raise rg.RunPodError("mode must be fast or quality")
    source = Path(ref_path)
    if not source.is_file():
        raise rg.RunPodError(f"reference image not found: {ref_path}")
    rows = [p.strip() for p in prompts if p and p.strip()]
    if nsfw:
        rows = [with_nsfw_trigger(p) for p in rows]
    if not rows:
        raise rg.RunPodError("a prompt is required")
    pod = pod_id or rg._pod_id(home, agent, opener=opener)
    root = rg.comfy_base(pod)
    try:
        rg.prepare_gpu_for_comfyui(home, agent, opener=opener, pod_id=pod)
    except Exception:
        pass
    w, h = resolve_size(source, width, height)
    stamp = date.today().isoformat()
    library = not out_dir
    folder = Path(home) / "media" / "runpod" / stamp if library else Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    label = MODES[mode]["label"]
    batch = uuid.uuid4().hex[:12]
    base_seed = int(seed) if seed is not None else random.SystemRandom().randint(1, 2**31 - 1)
    started = time.time()
    uploaded = rg._upload_image(opener, root, source)
    paths: list[str] = []
    markers: list[str] = []
    timings: list[float] = []
    sizes: list[tuple[int, int]] = []
    seeds: list[int] = []
    drives: list[dict] = []
    rg.touch_activity(home, pod, running=True)
    try:
        for index, prompt in enumerate(rows):
            if callable(is_cancelled) and is_cancelled():
                raise rg.BatchCancelledError("Run stopped by operator")
            one_seed = base_seed + index
            t0 = time.time()
            if publish and library:
                rg._progress(home, agent, f"RunPod Qwen-Image-Edit: generating {index + 1}/{len(rows)}", "running", stage="image", model=label, done=index, total=len(rows), batch=batch)
            graph = build_graph(uploaded, prompt, seed=one_seed, mode=mode, width=w, height=h, negative=negative,
                                prefix=f"herdz-qwen-edit-{mode}{'-nsfw' if nsfw else ''}",
                                nsfw=bool(nsfw), nsfw_strength=float(nsfw_strength))
            queued = rg._post(opener, root + "/prompt", "", {"prompt": graph, "client_id": "herdz-qwen-edit"})
            prompt_id = str(queued.get("prompt_id") or "")
            history = rg._wait_history(opener, root, prompt_id, tries=600, on_tick=lambda: rg.touch_activity(home, pod, running=True))
            status = history.get(prompt_id, {}).get("status") if isinstance(history.get(prompt_id), dict) else None
            filename = rg._first_output(history, prompt_id, image=True)
            data = rg._get_bytes(opener, root + f"/view?filename={filename}&type=output")
            if png_size(data) == (0, 0):
                raise rg.RunPodError(f"ComfyUI output is not a PNG ({status})" if status else "ComfyUI output is not a PNG")
            if library:
                name = f"{uuid.uuid4().hex[:12]}.png"
            else:
                name = f"qwen_edit_{mode}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{one_seed}.png"
            target = folder / name
            target.write_bytes(data)
            _owner_like(folder.parent if library else folder, target)
            paths.append(str(target))
            sizes.append(png_size(data))
            seeds.append(one_seed)
            timings.append(round(time.time() - t0, 2))
            if library:
                relative = f"runpod/{stamp}/{name}"
                rg.remember_image(Path(home), relative, agent=agent, batch=batch)
                markers.append(f"[[herdz-image:{relative}]]")
                if publish:
                    rg.publish_chat(Path(home), agent, markers[-1], kind="image", key=f"runpod:{batch}:{relative}")
                if drive:
                    drives.append(rg._post_upload_and_cleanup(home, agent, target, filename, opener=opener, category="reference", model_name="", media_kind="image"))
            rg.touch_activity(home, pod, running=True)
        if publish and library and len(paths) > 1:
            # Clean output: no "batch done" text card; finish the progress state and keep only the zip download marker.
            rg._progress(home, agent, "RunPod Qwen-Image-Edit: done", "done", stage="image", model=label, done=len(paths), total=len(rows), batch=batch)
            rg.publish_chat(Path(home), agent, f"[[herdz-zip:batch={batch}&agent={agent}]]", kind="batch", key=f"runpod:zip:{batch}")
    finally:
        rg.touch_activity(home, pod, running=False)
    elapsed = round(time.time() - started, 2)
    text = ""
    if markers:
        text += "\n" + "\n".join(markers)
    return {
        "paths": paths, "markers": markers, "batch": batch, "text": text, "mode": mode, "pod": pod,
        "elapsed": elapsed, "timings": timings, "sizes": sizes, "seeds": seeds, "drive": drives,
        "model_label": label, "nsfw": bool(nsfw),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate images from one reference photo with Qwen-Image-Edit-2511 on the active RunPod pod.")
    ap.add_argument("--ref", required=True, help="reference photo path")
    ap.add_argument("--prompt", required=True, action="append", help="scene prompt (repeat for several prompts)")
    ap.add_argument("--count", type=int, default=1, help="images per prompt (default 1)")
    ap.add_argument("--mode", choices=sorted(MODES), default="fast")
    ap.add_argument("--seed", type=int, default=None, help="seed (random if omitted)")
    ap.add_argument("--width", type=int, default=0)
    ap.add_argument("--height", type=int, default=0)
    ap.add_argument("--negative", default="")
    ap.add_argument("--out-dir", default="", help="write here instead of the HERDZ media library (no Drive upload)")
    ap.add_argument("--pod", default="", help="pod id (default: active/running HERDZ pod)")
    ap.add_argument("--home", default=os.environ.get("HERMES_SWARM_HOME", DEFAULT_HOME))
    ap.add_argument("--no-drive", action="store_true")
    ap.add_argument("--nsfw", action="store_true", help="stack the MCNL NSFW LoRA (Obliterated / adult mode) and add the 'nsfw' trigger")
    ap.add_argument("--nsfw-strength", type=float, default=DEFAULT_NSFW_STRENGTH, help=f"MCNL LoRA strength (default {DEFAULT_NSFW_STRENGTH})")
    ap.add_argument("--json", action="store_true", help="print a JSON summary instead of text")
    args = ap.parse_args(argv)
    count = max(1, min(int(args.count or 1), 30))
    prompts: list[str] = []
    for p in args.prompt:
        prompts.extend([p] * count)
    try:
        res = generate_qwen_edit(
            Path(args.home), AGENT, args.ref, prompts, opener=urlopen, mode=args.mode, seed=args.seed,
            width=args.width, height=args.height, negative=args.negative, out_dir=args.out_dir,
            pod_id=args.pod, drive=not args.no_drive,
            nsfw=bool(args.nsfw), nsfw_strength=float(args.nsfw_strength),
        )
    except Exception as exc:  # report the exact reason
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
        return 0
    for p, s, t, sd in zip(res["paths"], res["sizes"], res["timings"], res["seeds"]):
        print(f"OUTPUT: {p} ({s[0]}x{s[1]}, seed {sd}, {t}s)")
    print(f"MODE: {res['mode']}  POD: {res['pod']}" + ("  NSFW: on" if res.get("nsfw") else ""))
    print(f"ELAPSED: {res['elapsed']}s")
    for m in res["markers"]:
        print(m)
    return 0


if __name__ == "__main__":
    sys.exit(main())
