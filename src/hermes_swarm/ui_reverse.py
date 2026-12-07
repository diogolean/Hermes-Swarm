"""Screenshot study for the UI reverse-engineering profile.

Vision is Gemini 3.5 Flash-Lite on the free tier. DeepSeek writes BUILD.md from
the JSON descriptions. The client never puts an API key in a URL or an error.
"""

from __future__ import annotations

import base64
import io
import json
import math
import re
import struct
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import urllib.error
from pathlib import Path
from typing import Any, Callable
from urllib.request import Request

from hermes_swarm.inference.deepseek import DEEPSEEK_BASE_URL, ECONOMY_MODEL, estimate_cost, is_peak
from hermes_swarm.inference.openai_chat import OpenAIChatClient

VISION_MODEL = "gemini-3.5-flash-lite"
VISION_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{VISION_MODEL}:generateContent"
GEMINI_KEY = "GEMINI_API_KEY"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
ASSUMED_PROMPT_TOKENS = 400
ASSUMED_VISION_OUTPUT_TOKENS = 800
ASSUMED_BUILD_OUTPUT_TOKENS = 2500
ASSUMED_NOTE_TOKENS = 4000
# Paid standard rates, used only as a ceiling. The free tier of this model is $0.
# https://ai.google.dev/gemini-api/docs/pricing (gemini-3.5-flash-lite, 2026-12-07)
# gemini-2.5-flash-lite returns HTTP 404 for a new key: "no longer available to new users".
VISION_INPUT_PER_MILLION = Decimal("0.30")
VISION_OUTPUT_PER_MILLION = Decimal("2.50")
# https://ai.google.dev/gemini-api/docs/image-understanding (2026-12-06)
TILE_TOKENS = 258
_CARD = re.compile(r"(?:\d[ -]?){13,19}")
_FILLED_SECRET = re.compile(
    r"(?i)\b(?:password|senha|api[\s_-]?password|cvv|cvc)\b\s*[:=]\s*\S{4,}"
)


class UiReverseError(ValueError):
    """The study cannot continue."""


@dataclass(frozen=True)
class ImageJob:
    name: str
    data: bytes
    width: int
    height: int
    assumed_size: bool


def list_images(path: Path) -> list[ImageJob]:
    """Return screenshots from a folder or a zip, in filename order."""
    if path.is_dir():
        files = [item for item in path.iterdir() if item.is_file() and item.suffix.lower() in IMAGE_SUFFIXES]
        files.sort(key=lambda item: item.name.lower())
        return [_job(item.name, item.read_bytes()) for item in files]
    if path.is_file() and path.suffix.lower() == ".zip":
        return _zip_images(path)
    raise UiReverseError("run expects a folder or a zip of screenshots")


def image_tokens(width: int, height: int) -> int:
    """Token count from the published Gemini tile rule."""
    if width <= 0 or height <= 0:
        return TILE_TOKENS
    if width <= 384 and height <= 384:
        return TILE_TOKENS
    crop = max(1, math.floor(min(width, height) / 1.5))
    tiles = math.ceil(width / crop) * math.ceil(height / crop)
    return tiles * TILE_TOKENS


def text_model(name: str) -> str:
    """DeepSeek V4 Flash is the default writer. DeepSeek V4 Pro is the stronger writer. Vision stays Gemini."""
    from hermes_swarm.inference.deepseek import ECONOMY_MODEL as FLASH
    from hermes_swarm.inference.deepseek import STRONG_MODEL as PRO
    from hermes_swarm.inference.deepseek import family

    chosen = (name or FLASH).strip()
    if family(chosen) is None or chosen not in {FLASH, PRO}:
        raise UiReverseError("o texto do BUILD.md usa DeepSeek V4 Flash (deepseek-flash) ou DeepSeek V4 Pro (deepseek-v4-pro)")
    return chosen


def estimate_study(
    jobs: list[ImageJob],
    *,
    notes_tokens: int = ASSUMED_NOTE_TOKENS,
    moment: datetime | None = None,
    reason_model: str = ECONOMY_MODEL,
) -> dict[str, object]:
    """Price a zip before any model call. Free-tier vision is zero."""
    chosen = text_model(reason_model)
    vision_in = 0
    for job in jobs:
        vision_in += image_tokens(job.width, job.height) + ASSUMED_PROMPT_TOKENS
    vision_out = ASSUMED_VISION_OUTPUT_TOKENS * len(jobs)
    reason_in = (ASSUMED_VISION_OUTPUT_TOKENS * len(jobs)) + notes_tokens
    when = moment or datetime.now(timezone.utc)
    peak = is_peak(when)
    miss, output = _text_rates(chosen, peak)
    reason = (Decimal(reason_in) * miss + Decimal(ASSUMED_BUILD_OUTPUT_TOKENS) * output) / Decimal(1_000_000)
    vision_paid = (
        Decimal(vision_in) * VISION_INPUT_PER_MILLION + Decimal(vision_out) * VISION_OUTPUT_PER_MILLION
    ) / Decimal(1_000_000)
    return {
        "images": len(jobs),
        "vision_model": VISION_MODEL,
        "vision_input_tokens_assumed": vision_in,
        "vision_output_tokens_assumed": vision_out,
        "vision_usd_free_tier": "0",
        "vision_usd_if_billed": _money(vision_paid),
        "reason_model": chosen,
        "reason_input_tokens_assumed": reason_in,
        "reason_output_tokens_assumed": ASSUMED_BUILD_OUTPUT_TOKENS,
        "reason_window": "peak" if peak else "off-peak",
        "reason_usd": _money(reason),
        "sources": [
            "https://ai.google.dev/gemini-api/docs/pricing",
            "https://ai.google.dev/gemini-api/docs/image-understanding",
            "https://api-docs.deepseek.com/quick_start/pricing",
        ],
    }


def run_study(
    path: Path,
    output: Path,
    *,
    gemini_key: str,
    deepseek_key: str,
    logged_in_from: str = "",
    opener: Callable | None = None,
    reasoner: Callable[[str], str] | None = None,
    reason_model: str = ECONOMY_MODEL,
) -> dict[str, object]:
    """Describe each screenshot, then write BUILD.md. Secrets are not kept."""
    jobs = list_images(path)
    if not jobs:
        raise UiReverseError("no screenshots in that folder or zip")
    if not gemini_key.strip():
        raise UiReverseError("GEMINI_API_KEY is missing. Create it in Google AI Studio, free tier.")
    if reasoner is None and not deepseek_key.strip():
        raise UiReverseError("DEEPSEEK_API_KEY is missing")
    boundary = _boundary(jobs, logged_in_from)
    notes = _context_notes(path)
    output.mkdir(parents=True, exist_ok=True)
    screens_dir = output / "screens"
    screens_dir.mkdir(parents=True, exist_ok=True)
    kept: list[dict[str, Any]] = []
    skipped: list[str] = []
    for index, job in enumerate(jobs, start=1):
        described = describe_image(job, index, gemini_key, opener)
        if logged_in_from:
            described["logado"] = index >= boundary
        if described.get("pular"):
            skipped.append(job.name)
            (screens_dir / f"{index:02d}-{_safe_stem(job.name)}.json").write_text(
                json.dumps({"arquivo": job.name, "ordem": index, "pular": True, "motivo": "segredo visivel"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            continue
        kept.append(described)
        (screens_dir / f"{index:02d}-{_safe_stem(job.name)}.json").write_text(
            json.dumps(described, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    prompt = _build_prompt(kept, skipped, notes, logged_in_from)
    chosen = text_model(reason_model)
    if reasoner is None:
        text = _deepseek_build(prompt, deepseek_key, chosen)
    else:
        text = reasoner(prompt)
    if not text.strip():
        raise UiReverseError("the plan came back empty")
    build_path = output / "BUILD.md"
    build_path.write_text(text.strip() + "\n", encoding="utf-8")
    return {"build": str(build_path), "screens": len(kept), "skipped": skipped, "reason_model": chosen, "vision_model": VISION_MODEL}


def describe_image(job: ImageJob, ordem: int, api_key: str, opener: Callable | None) -> dict[str, Any]:
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": _vision_prompt(job.name, ordem)},
                    {"inlineData": {"mimeType": _mime(job.name), "data": base64.b64encode(job.data).decode("ascii")}},
                ],
            }
        ],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    if api_key in VISION_URL:
        raise UiReverseError("refusing to put the vision key in the URL")
    request = Request(
        VISION_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    raw = _read_response(request, opener or _default_open, api_key)
    parsed = _parse_screen(raw, job.name, ordem)
    if _contains_secret(parsed):
        return {"arquivo": job.name, "ordem": ordem, "pular": True, "motivo": "segredo visivel"}
    parsed["pular"] = False
    return parsed


def describe_request_url(api_key: str) -> str:
    """The URL the vision client calls. The key is not part of it."""
    if api_key and api_key in VISION_URL:
        raise UiReverseError("refusing to put the vision key in the URL")
    return VISION_URL


def _text_rates(model: str, peak: bool) -> tuple[Decimal, Decimal]:
    """Cache-miss input and output, USD per million tokens, from the published table."""
    from hermes_swarm.inference.deepseek import _OFF_PEAK, _PEAK, family

    kind = family(model)
    table = _PEAK if peak else _OFF_PEAK
    _hit, miss, output = table[kind or "flash"]
    return miss, output


def _deepseek_build(prompt: str, api_key: str, model: str) -> str:
    client = OpenAIChatClient(
        provider="deepseek",
        base_url=DEEPSEEK_BASE_URL + "/v1",
        api_key=api_key,
        cost_for=estimate_cost,
    )
    completion = client.complete(
        model=model,
        messages=[
            {"role": "system", "content": "Você escreve BUILD.md curto, em português do Brasil. Não copie senha, cartão ou asset."},
            {"role": "user", "content": prompt},
        ],
        max_tokens=4096,
        extra_body={"thinking": {"type": "disabled"}},
    )
    return completion.content or ""


def _vision_prompt(arquivo: str, ordem: int) -> str:
    return (
        "Descreva esta captura de interface. Responda só JSON com as chaves "
        "arquivo, ordem, url_visivel, tela, logado, layout, componentes, textos_chave, "
        "acoes_possiveis, dados_mostrados, dores_ux. "
        f"arquivo={arquivo!r}. ordem={ordem}. logado é boolean. As listas são de strings curtas. "
        "Se aparecer senha, senha de API, número de cartão ou CVV, responda só "
        '{"pular": true, "motivo": "segredo visivel"} e não transcreva o segredo. '
        "Não invente texto que não está na imagem."
    )


def _build_prompt(screens: list[dict[str, Any]], skipped: list[str], notes: str, logged_in_from: str) -> str:
    boundary = logged_in_from or "PENDENCIA: o operador ainda não disse em qual arquivo começa a parte logada"
    return "\n".join(
        [
            "Escreva BUILD.md para um painel nosso, melhor que o estudado. Não copie marca, código ou assets.",
            "Metodologia: engenharia reversa de UX em modo observação (res / reverse-engineering-saas). Cada afirmação é FATO, HIPOTESE ou PENDENCIA.",
            "FATO só do que está no JSON. HIPOTESE é inferência. PENDENCIA é o que estas capturas não mostram.",
            "Seções, nesta ordem: inventário de telas, fluxos, dores de UX com o nome do arquivo, oportunidades priorizadas, telas propostas com checklist de aceite verificável, separação FATO/HIPOTESE/PENDENCIA.",
            "Oportunidades já pedidas, marque como direção e não como fato visto: chave única em 1 clique, primeira chamada em 60 s, custo antes de cada chamada com sandbox padrão, calculadora de custo, erros legíveis, onboarding com no máximo 1 pergunta.",
            "Fluxos que não aparecem nas capturas ficam como PENDENCIA: cadastro, onboarding, primeira chamada, chave de API, playground, recarga, uso e erros.",
            f"Parte logada a partir de: {boundary}.",
            "Arquivos ignorados por segredo visível: " + (", ".join(skipped) if skipped else "nenhum") + ".",
            "Notas e mapa público, se houver:",
            notes or "(nenhuma nota junto das capturas)",
            "JSON das telas, na ordem do nome do arquivo:",
            json.dumps(screens, ensure_ascii=False),
        ]
    )


def _parse_screen(raw: str, arquivo: str, ordem: int) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        payload = json.loads(text or "{}")
    except json.JSONDecodeError as exc:
        raise UiReverseError(f"{arquivo} vision reply was not JSON") from exc
    if not isinstance(payload, dict):
        raise UiReverseError(f"{arquivo} vision reply was not an object")
    if payload.get("pular") is True:
        return {"arquivo": arquivo, "ordem": ordem, "pular": True, "motivo": "segredo visivel"}
    lists = ("componentes", "textos_chave", "acoes_possiveis", "dados_mostrados", "dores_ux")
    screen: dict[str, Any] = {
        "arquivo": arquivo,
        "ordem": ordem,
        "url_visivel": str(payload.get("url_visivel") or ""),
        "tela": str(payload.get("tela") or ""),
        "logado": bool(payload.get("logado")),
        "layout": str(payload.get("layout") or ""),
    }
    for name in lists:
        value = payload.get(name) or []
        screen[name] = [str(item) for item in value] if isinstance(value, list) else [str(value)]
    return screen


def _contains_secret(payload: dict[str, Any]) -> bool:
    for value in _strings(payload):
        if _CARD.search(value) or _FILLED_SECRET.search(value):
            return True
    return False


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        found: list[str] = []
        for item in value.values():
            found.extend(_strings(item))
        return found
    if isinstance(value, list):
        found = []
        for item in value:
            found.extend(_strings(item))
        return found
    return []


def _context_notes(path: Path) -> str:
    folder = path if path.is_dir() else path.parent
    chunks: list[str] = []
    for name in ("notas-para-build.txt", "dataforseo-ux-map.md"):
        file = folder / name
        if file.is_file():
            chunks.append(f"## {name}\n" + file.read_text(encoding="utf-8", errors="replace")[:20000])
    return "\n\n".join(chunks)


def _boundary(jobs: list[ImageJob], logged_in_from: str) -> int:
    if not logged_in_from:
        return 10**9
    names = [job.name.lower() for job in jobs]
    target = logged_in_from.strip().lower()
    if target not in names:
        raise UiReverseError("logged-in file was not in the screenshot list")
    return names.index(target) + 1


def _zip_images(path: Path) -> list[ImageJob]:
    jobs: list[ImageJob] = []
    with zipfile.ZipFile(path) as archive:
        names = sorted(
            (info for info in archive.infolist() if not info.is_dir()),
            key=lambda info: Path(info.filename).name.lower(),
        )
        for info in names:
            member = Path(info.filename)
            if member.is_absolute() or ".." in member.parts:
                raise UiReverseError("zip member escapes the archive")
            if member.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            jobs.append(_job(member.name, archive.read(info)))
    return jobs


def _job(name: str, data: bytes) -> ImageJob:
    width, height, assumed = _dimensions(name, data)
    return ImageJob(name=name, data=data, width=width, height=height, assumed_size=assumed)


def _dimensions(name: str, data: bytes) -> tuple[int, int, bool]:
    suffix = Path(name).suffix.lower()
    if suffix == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height), False
    if suffix in {".jpg", ".jpeg"}:
        found = _jpeg_size(data)
        if found:
            return found[0], found[1], False
    return 1920, 1080, True


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    view = io.BytesIO(data)
    if view.read(2) != b"\xff\xd8":
        return None
    while True:
        marker = view.read(1)
        if marker != b"\xff":
            return None
        kind = view.read(1)
        while kind == b"\xff":
            kind = view.read(1)
        if kind in {b"\xc0", b"\xc1", b"\xc2"}:
            view.read(3)
            height, width = struct.unpack(">HH", view.read(4))
            return int(width), int(height)
        size_raw = view.read(2)
        if len(size_raw) < 2:
            return None
        size = struct.unpack(">H", size_raw)[0]
        view.seek(size - 2, 1)


def _mime(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if suffix == ".png":
        return "image/png"
    if suffix == ".webp":
        return "image/webp"
    return "image/jpeg"


def _safe_stem(name: str) -> str:
    stem = Path(name).stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-")
    return cleaned or "screen"


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def _read_response(request: Request, opener: Callable, api_key: str) -> str:
    try:
        with opener(request, timeout=60) as response:
            body = response.read()
    except UiReverseError:
        raise
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw = exc.read().decode("utf-8", "replace").replace(api_key, "")
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                detail = str(parsed["error"].get("message") or "")
        except Exception:
            detail = ""
        host = request.full_url.split("/")[2]
        text = f"{host} HTTP {exc.code} {detail}".replace(api_key, "")
        raise UiReverseError(text[:200] or "vision request failed") from None
    except Exception as exc:
        text = str(exc).replace(api_key, "")
        raise UiReverseError(text[:120] or "vision request failed") from None
    if api_key:
        body = body.replace(api_key.encode(), b"")
    try:
        payload = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise UiReverseError("vision reply was not JSON") from exc
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    if not isinstance(candidates, list) or not candidates:
        raise UiReverseError("vision reply had no candidate")
    content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list) or not parts or not isinstance(parts[0], dict):
        raise UiReverseError("vision reply had no text")
    return str(parts[0].get("text") or "")


def _default_open(request: Request, timeout: float = 60):
    from urllib.request import urlopen

    return urlopen(request, timeout=timeout)
