"""Screenshot study for the UI reverse-engineering profile.

Each screen is described by Gemini 3.5 Flash-Lite. Gemini 3.8 Flash reviews the
flow once, from that JSON, without sending the pixels again. DeepSeek V4 Pro writes
BUILD.md by default with reasoning_effort high. Gemini 4 Hydrogen is optional for
the writer; DeepSeek V4 Pro is the fallback if Hydrogen fails. Both Gemini vision
models are on the free tier. The client never puts an API key in a URL or an error.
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

from hermes_swarm.inference.deepseek import DEEPSEEK_BASE_URL, STRONG_MODEL, estimate_cost, is_peak
from hermes_swarm.inference.openai_chat import OpenAIChatClient
from hermes_swarm.inference.usage import Usage

VISION_MODEL = "gemini-3.5-flash-lite"
REVIEW_MODEL = "gemini-3.8-flash"
WRITER_MODEL = "gemini-4-hydrogen"
VISION_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{VISION_MODEL}:generateContent"
GEMINI_KEY = "GEMINI_API_KEY"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
ASSUMED_PROMPT_TOKENS = 400
ASSUMED_VISION_OUTPUT_TOKENS = 800
ASSUMED_REVIEW_INPUT_TOKENS = 1500
ASSUMED_REVIEW_OUTPUT_TOKENS = 800
ASSUMED_BUILD_OUTPUT_TOKENS = 2500
ASSUMED_NOTE_TOKENS = 4000
REASONING_EFFORTS = ("low", "high", "max")
# Paid standard rates, used only as a ceiling. Free-tier input and output are $0.
# https://ai.google.dev/gemini-api/docs/pricing read 2026-12-07.
# gemini-3.5-flash-lite: $0.30 / $2.50. gemini-3.8-flash through 2026-12-31: $0.75 / $3.75.
# gemini-2.5-flash-lite returns HTTP 404 for a new key: "no longer available to new users".
# Flash-Lite describes every screen. 3.8 Flash is the stronger free Flash and reviews once.
GEMINI_MODELS = {
    "gemini-3.5-flash-lite": {"label": "Gemini 3.5 Flash-Lite", "input": Decimal("0.30"), "output": Decimal("2.50")},
    "gemini-3.8-flash": {"label": "Gemini 3.8 Flash", "input": Decimal("0.75"), "output": Decimal("3.75")},
    # https://ai.google.dev/gemini-api/docs/models/gemini-4-hydrogen (2026-12-07)
    WRITER_MODEL: {
        "label": "Gemini 4 Hydrogen · Google",
        "input": Decimal("1.50"),
        "output": Decimal("7.50"),
    },
}
VISION_INPUT_PER_MILLION = GEMINI_MODELS[VISION_MODEL]["input"]
VISION_OUTPUT_PER_MILLION = GEMINI_MODELS[VISION_MODEL]["output"]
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
    """BUILD.md writer: DeepSeek V4 Flash or Pro by default; Gemini 4 Hydrogen when chosen."""
    from hermes_swarm.inference.deepseek import ECONOMY_MODEL as FLASH
    from hermes_swarm.inference.deepseek import STRONG_MODEL as PRO
    from hermes_swarm.inference.deepseek import family

    chosen = (name or FLASH).strip()
    if chosen == WRITER_MODEL:
        return WRITER_MODEL
    if family(chosen) is None or chosen not in {FLASH, PRO}:
        raise UiReverseError(
            "o texto do BUILD.md usa Gemini 4 Hydrogen (gemini-4-hydrogen), "
            "DeepSeek V4 Flash (deepseek-flash) ou DeepSeek V4 Pro (deepseek-v4-pro)"
        )
    return chosen


def is_gemini_writer(model: str) -> bool:
    return (model or "").strip() == WRITER_MODEL


def hydrogen_thinking_level(effort: str) -> str:
    """Map study reasoning_effort to Gemini thinking_level."""
    level = (effort or "high").strip().lower()
    if level in {"none", "off", "disabled"}:
        return "low"
    if level == "max":
        return "xhigh"
    if level in {"low", "medium", "high", "xhigh"}:
        return level
    return "high"


def study_config(raw: dict | None = None) -> dict[str, str]:
    """The two vision models, the writer, and the reasoning level. Unknown values fall back."""
    data = raw or {}
    try:
        reason = text_model(str(data.get("reason_model") or STRONG_MODEL))
    except UiReverseError:
        reason = STRONG_MODEL
    effort = str(data.get("reasoning_effort") or "high").strip().lower()
    if effort not in REASONING_EFFORTS and effort not in {"none", "off", "disabled"}:
        effort = "high"
    if effort in {"off", "disabled"}:
        effort = "none"
    return {
        "vision_model": _gemini_choice(str(data.get("vision_model") or ""), VISION_MODEL),
        "review_model": _gemini_choice(str(data.get("review_model") or ""), REVIEW_MODEL),
        "reason_model": reason,
        "reasoning_effort": effort,
    }


def writer_controls(effort: str) -> dict[str, object]:
    """DeepSeek chat-completions thinking controls.

    The API accepts reasoning_effort low, high, and max. none disables thinking.
    https://api-docs.deepseek.com/guides/thinking_mode
    """
    level = study_config({"reasoning_effort": effort})["reasoning_effort"]
    if level == "none":
        return {"thinking": {"type": "disabled"}}
    return {"thinking": {"type": "enabled"}, "reasoning_effort": level}


def asks_study_record(text: str) -> bool:
    """True when the user asks which files arrived and which models ran."""
    words = " ".join((text or "").lower().split())
    if not words:
        return False
    listing = any(token in words for token in ("liste", "lista", "quais"))
    files = any(token in words for token in ("arquivo", "imagem", "zip"))
    models = "modelo" in words
    used = any(token in words for token in ("usou", "usaram", "usados"))
    received = "recebeu" in words or "recebidos" in words
    return listing and ((files and (models or received)) or (models and used))


def ledger_reply(ledger: dict | None, config: dict | None = None) -> str:
    """Answer from the saved study or, if there is none, from the agent config."""
    if isinstance(ledger, dict) and "files" in ledger:
        return format_ledger(ledger).strip()
    saved = study_config(config)
    return "\n".join(
        [
            "Ainda não há um estudo gravado neste agente.",
            "Estes modelos saem da configuração do agente, não de uma resposta inventada.",
            f"Descrição de cada tela: {saved['vision_model']}",
            f"Revisão do fluxo: {saved['review_model']}",
            f"Texto do BUILD.md: {saved['reason_model']}",
            f"Raciocínio: {saved['reasoning_effort']}",
            "Arquivos recebidos: nenhum",
            "Imagens lidas: 0",
        ]
    )


def format_ledger(ledger: dict) -> str:
    """Footer shared by BUILD.md and the chat."""
    files = [str(name) for name in ledger.get("files") or []]
    lines = [
        "---",
        "Registro do estudo",
        "Estes dados saem da configuração e das chamadas, não do texto gerado acima.",
        "Arquivos recebidos: " + (", ".join(files) if files else "nenhum"),
        f"Imagens lidas: {int(ledger.get('images_read') or 0)}",
        f"Imagens no BUILD.md: {int(ledger.get('images_kept') or 0)}",
    ]
    skipped = [str(name) for name in ledger.get("images_skipped") or []]
    if skipped:
        lines.append("Imagens ignoradas por segredo visível: " + ", ".join(skipped))
    for stage in ledger.get("stages") or []:
        if isinstance(stage, dict):
            lines.append(_stage_line(stage))
    lines.append(
        "A API da DeepSeek aceita reasoning_effort low, high e max. "
        "none desliga o thinking. O padrão publicado é high."
    )
    lines.append("Visão no free tier: US$ 0. O valor 'se fosse cobrado' é o teto da tabela paga, não uma cobrança.")
    lines.append("DeepSeek não tem free tier neste fluxo. O dólar do texto é a tabela publicada.")
    return "\n".join(lines) + "\n"


def load_study_config(home: Path) -> dict[str, str]:
    path = home / "swarm-bot" / "ui-reverse-config.json"
    if not path.is_file():
        return study_config(None)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return study_config(None)
    return study_config(raw if isinstance(raw, dict) else None)


def save_study_config(home: Path, raw: dict) -> dict[str, str]:
    saved = study_config(raw)
    path = home / "swarm-bot" / "ui-reverse-config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
    return saved


def load_last_ledger(home: Path) -> dict | None:
    path = home / "swarm-bot" / "ui-reverse-last.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def save_last_ledger(home: Path, ledger: dict) -> None:
    path = home / "swarm-bot" / "ui-reverse-last.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def estimate_study(
    jobs: list[ImageJob],
    *,
    notes_tokens: int = ASSUMED_NOTE_TOKENS,
    moment: datetime | None = None,
    reason_model: str = STRONG_MODEL,
    vision_model: str = VISION_MODEL,
    review_model: str = REVIEW_MODEL,
) -> dict[str, object]:
    """Price a zip before any model call. Free-tier vision is zero."""
    chosen = text_model(reason_model)
    vision = _gemini_choice(vision_model, VISION_MODEL)
    review = _gemini_choice(review_model, REVIEW_MODEL)
    vision_in = 0
    for job in jobs:
        vision_in += image_tokens(job.width, job.height) + ASSUMED_PROMPT_TOKENS
    vision_out = ASSUMED_VISION_OUTPUT_TOKENS * len(jobs)
    review_in = ASSUMED_REVIEW_INPUT_TOKENS if jobs else 0
    review_out = ASSUMED_REVIEW_OUTPUT_TOKENS if jobs else 0
    reason_in = (ASSUMED_VISION_OUTPUT_TOKENS * len(jobs)) + notes_tokens + review_out
    when = moment or datetime.now(timezone.utc)
    peak = is_peak(when)
    if is_gemini_writer(chosen):
        reason_usd = _gemini_usd(chosen, reason_in, ASSUMED_BUILD_OUTPUT_TOKENS)
        reason_window = "free-tier"
        reasoning_effort = "high"
    else:
        miss, output = _text_rates(chosen, peak)
        reason_usd = _money((Decimal(reason_in) * miss + Decimal(ASSUMED_BUILD_OUTPUT_TOKENS) * output) / Decimal(1_000_000))
        reason_window = "peak" if peak else "off-peak"
        reasoning_effort = "high"
    return {
        "images": len(jobs),
        "vision_model": vision,
        "vision_input_tokens_assumed": vision_in,
        "vision_output_tokens_assumed": vision_out,
        "vision_usd_free_tier": "0",
        "vision_usd_if_billed": _gemini_usd(vision, vision_in, vision_out),
        "review_model": review,
        "review_input_tokens_assumed": review_in,
        "review_output_tokens_assumed": review_out,
        "review_usd_free_tier": "0",
        "review_usd_if_billed": _gemini_usd(review, review_in, review_out),
        "reason_model": chosen,
        "reason_input_tokens_assumed": reason_in,
        "reason_output_tokens_assumed": ASSUMED_BUILD_OUTPUT_TOKENS,
        "reason_window": reason_window,
        "reason_usd": reason_usd,
        "reasoning_effort": reasoning_effort,
        "sources": [
            "https://ai.google.dev/gemini-api/docs/pricing",
            "https://ai.google.dev/gemini-api/docs/image-understanding",
            "https://api-docs.deepseek.com/quick_start/pricing",
            "https://api-docs.deepseek.com/guides/thinking_mode",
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
    reason_model: str = STRONG_MODEL,
    vision_model: str = VISION_MODEL,
    review_model: str = REVIEW_MODEL,
    reasoning_effort: str = "high",
    method_skill: str = "",
    on_progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, object]:
    """Describe each screenshot, review the flow, then write BUILD.md."""
    jobs = list_images(path)
    if not jobs:
        raise UiReverseError("no screenshots in that folder or zip")
    if not gemini_key.strip():
        raise UiReverseError("GEMINI_API_KEY is missing. Create it in Google AI Studio, free tier.")
    if reasoner is None and not deepseek_key.strip():
        raise UiReverseError("DEEPSEEK_API_KEY is missing")
    options = study_config(
        {
            "vision_model": vision_model,
            "review_model": review_model,
            "reason_model": reason_model,
            "reasoning_effort": reasoning_effort,
        }
    )
    boundary = _boundary(jobs, logged_in_from)
    notes = _context_notes(path)
    output.mkdir(parents=True, exist_ok=True)
    screens_dir = output / "screens"
    screens_dir.mkdir(parents=True, exist_ok=True)
    kept: list[dict[str, Any]] = []
    skipped: list[str] = []
    vision_in = 0
    vision_out = 0
    vision_gaps = 0
    for index, job in enumerate(jobs, start=1):
        if on_progress is not None:
            on_progress("vision", index, len(jobs))
        described, pin, pout, had_usage = _describe(job, index, gemini_key, opener, options["vision_model"])
        if had_usage:
            vision_in += pin
            vision_out += pout
        else:
            vision_gaps += 1
            vision_in += image_tokens(job.width, job.height) + ASSUMED_PROMPT_TOKENS
            vision_out += ASSUMED_VISION_OUTPUT_TOKENS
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
    review_text, review_in, review_out, review_usage, review_error = _review(
        kept, skipped, gemini_key, opener, options["review_model"]
    )
    if review_error:
        review_in = 0
        review_out = 0
    elif not review_usage:
        review_in = ASSUMED_REVIEW_INPUT_TOKENS
        review_out = ASSUMED_REVIEW_OUTPUT_TOKENS
    prompt = _build_prompt(kept, skipped, notes, logged_in_from, review_text or review_error, method_skill)
    build_options = dict(options)
    used_writer = build_options["reason_model"]
    effort = build_options["reasoning_effort"]
    if reasoner is None:
        if is_gemini_writer(used_writer):
            try:
                text, writer = _gemini_build(prompt, gemini_key, used_writer, effort, opener)
            except UiReverseError:
                used_writer = STRONG_MODEL
                build_options["reason_model"] = used_writer
                text, writer = _deepseek_build(prompt, deepseek_key, used_writer, effort)
                writer["fallback_from"] = WRITER_MODEL
        else:
            text, writer = _deepseek_build(prompt, deepseek_key, used_writer, effort)
    else:
        text = reasoner(prompt)
        writer = {"input_tokens": 0, "output_tokens": 0, "usd": "", "window": "", "from_api": False}
    if not text.strip():
        raise UiReverseError("the plan came back empty")
    if not writer["from_api"]:
        assumed_in = (ASSUMED_VISION_OUTPUT_TOKENS * len(jobs)) + ASSUMED_NOTE_TOKENS + review_out
        if is_gemini_writer(used_writer):
            writer = {
                "input_tokens": assumed_in,
                "output_tokens": ASSUMED_BUILD_OUTPUT_TOKENS,
                "usd": _gemini_usd(used_writer, assumed_in, ASSUMED_BUILD_OUTPUT_TOKENS),
                "window": "free-tier",
                "from_api": False,
            }
        else:
            writer = _assumed_writer(used_writer, assumed_in, ASSUMED_BUILD_OUTPUT_TOKENS)
    ledger = _ledger(
        jobs,
        kept,
        skipped,
        options,
        vision_in,
        vision_out,
        vision_gaps,
        review_in,
        review_out,
        review_usage,
        review_error,
        writer,
        build_options,
    )
    footer = format_ledger(ledger)
    build_path = output / "BUILD.md"
    build_path.write_text(text.strip() + "\n\n" + footer, encoding="utf-8")
    (output / "ledger.json").write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "build": str(build_path),
        "screens": len(kept),
        "skipped": skipped,
        "reason_model": used_writer,
        "vision_model": options["vision_model"],
        "review_model": options["review_model"],
        "reasoning_effort": effort,
        "ledger": ledger,
        "summary": footer,
    }


def describe_image(
    job: ImageJob,
    ordem: int,
    api_key: str,
    opener: Callable | None,
    model: str = VISION_MODEL,
) -> dict[str, Any]:
    screen, _pin, _pout, _had = _describe(job, ordem, api_key, opener, model)
    return screen


def describe_request_url(api_key: str, model: str = VISION_MODEL) -> str:
    """The URL the vision client calls. The key is not part of it."""
    url = vision_url(model)
    if api_key and api_key in url:
        raise UiReverseError("refusing to put the vision key in the URL")
    return url


def vision_url(model: str) -> str:
    chosen = _gemini_choice(model, VISION_MODEL)
    return f"https://generativelanguage.googleapis.com/v1beta/models/{chosen}:generateContent"


def _describe(
    job: ImageJob,
    ordem: int,
    api_key: str,
    opener: Callable | None,
    model: str,
) -> tuple[dict[str, Any], int, int, bool]:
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
    raw, pin, pout = _gemini(vision_url(model), payload, api_key, opener)
    parsed = _parse_screen(raw, job.name, ordem)
    if _contains_secret(parsed):
        return {"arquivo": job.name, "ordem": ordem, "pular": True, "motivo": "segredo visivel"}, pin, pout, pin > 0 or pout > 0
    parsed["pular"] = False
    return parsed, pin, pout, pin > 0 or pout > 0


def _review(
    screens: list[dict[str, Any]],
    skipped: list[str],
    api_key: str,
    opener: Callable | None,
    model: str,
) -> tuple[str, int, int, bool, str]:
    payload = {
        "contents": [{"role": "user", "parts": [{"text": _review_prompt(screens, skipped)}]}],
        "generationConfig": {"temperature": 0},
    }
    try:
        raw, pin, pout = _gemini(vision_url(model), payload, api_key, opener)
    except UiReverseError as exc:
        return "", 0, 0, False, str(exc)[:200]
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    return text, pin, pout, pin > 0 or pout > 0, ""


def _gemini(url: str, payload: dict[str, Any], api_key: str, opener: Callable | None) -> tuple[str, int, int]:
    if api_key and api_key in url:
        raise UiReverseError("refusing to put the vision key in the URL")
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    return _read_response(request, opener or _default_open, api_key)


def _review_prompt(screens: list[dict[str, Any]], skipped: list[str]) -> str:
    return "\n".join(
        [
            "Revise estas descrições de telas e consolide o fluxo. Não invente tela que não esteja no JSON.",
            "Marque cada frase como FATO, HIPOTESE ou PENDENCIA.",
            "Responda em português, curto: a ordem do fluxo e o que ainda não aparece.",
            "Arquivos ignorados por segredo visível: " + (", ".join(skipped) if skipped else "nenhum") + ".",
            json.dumps(screens, ensure_ascii=False),
        ]
    )


def _writer_stage_note(effort: str, model: str, writer: dict[str, object]) -> str:
    bits = []
    if is_gemini_writer(model):
        bits.append(f"thinking_level {hydrogen_thinking_level(effort)}")
    else:
        bits.append("reasoning_effort " + effort)
    bits.append("Tokens de raciocínio entram na saída quando a API os devolve.")
    if writer.get("fallback_from"):
        bits.append(f"Fallback de {writer['fallback_from']} após falha do Hydrogen.")
    return " ".join(bits)


def _writer_label(model: str) -> str:
    if model in GEMINI_MODELS:
        return str(GEMINI_MODELS[model]["label"])
    from hermes_swarm.inference.deepseek import ECONOMY_MODEL as FLASH

    if model == STRONG_MODEL:
        return "DeepSeek V4 Pro"
    if model == FLASH:
        return "DeepSeek V4 Flash"
    return model


def _ledger(
    jobs: list[ImageJob],
    kept: list[dict[str, Any]],
    skipped: list[str],
    options: dict[str, str],
    vision_in: int,
    vision_out: int,
    vision_gaps: int,
    review_in: int,
    review_out: int,
    review_usage: bool,
    review_error: str,
    writer: dict[str, object],
    build_options: dict[str, str] | None = None,
) -> dict[str, object]:
    options = build_options or options
    vision_source = "api" if jobs and vision_gaps == 0 else "estimado" if vision_gaps == len(jobs) else "misto"
    review_note = "Revisão do JSON, sem reenviar as fotos."
    review_source = "api" if review_usage else "estimado"
    if review_error:
        review_note = f"A revisão falhou ({review_error}). O BUILD.md usou as descrições."
        review_source = "nao chamado"
    effort = options["reasoning_effort"]
    return {
        "files": [job.name for job in jobs],
        "images_read": len(jobs),
        "images_kept": len(kept),
        "images_skipped": skipped,
        "stages": [
            {
                "stage": "descricao",
                "model": options["vision_model"],
                "label": GEMINI_MODELS[options["vision_model"]]["label"],
                "images": len(jobs),
                "input_tokens": vision_in,
                "output_tokens": vision_out,
                "tokens_source": vision_source,
                "usd_free": "0",
                "usd_if_billed": _gemini_usd(options["vision_model"], vision_in, vision_out),
                "note": "Uma chamada por imagem.",
            },
            {
                "stage": "revisao",
                "model": options["review_model"],
                "label": GEMINI_MODELS[options["review_model"]]["label"],
                "images": 0,
                "input_tokens": review_in,
                "output_tokens": review_out,
                "tokens_source": review_source,
                "usd_free": "0",
                "usd_if_billed": _gemini_usd(options["review_model"], review_in, review_out),
                "note": review_note,
            },
            {
                "stage": "texto",
                "model": options["reason_model"],
                "label": _writer_label(options["reason_model"]),
                "effort": effort,
                "images": 0,
                "input_tokens": int(writer.get("input_tokens") or 0),
                "output_tokens": int(writer.get("output_tokens") or 0),
                "tokens_source": "api" if writer.get("from_api") else "estimado",
                "usd": str(writer.get("usd") or "0"),
                "window": str(writer.get("window") or ""),
                "note": _writer_stage_note(effort, options["reason_model"], writer),
            },
        ],
    }


def _assumed_writer(model: str, prompt_tokens: int, output_tokens: int) -> dict[str, object]:
    usage = Usage(
        prompt_tokens=prompt_tokens,
        completion_tokens=output_tokens,
        total_tokens=prompt_tokens + output_tokens,
        cache_miss_tokens=prompt_tokens,
    )
    usd, basis = estimate_cost(model, usage)
    window = "peak" if "peak" in basis and "off-peak" not in basis else "off-peak"
    return {
        "input_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "usd": usd or "0",
        "window": window,
        "from_api": False,
    }


def _stage_line(stage: dict) -> str:
    titles = {
        "descricao": "1. Descrição de cada tela",
        "revisao": "2. Revisão do fluxo",
        "texto": "3. Texto do BUILD.md",
    }
    title = titles.get(str(stage.get("stage") or ""), str(stage.get("stage") or "etapa"))
    model = str(stage.get("model") or "")
    label = str(stage.get("label") or model)
    parts = [f"{title}: {label} ({model})"]
    if stage.get("effort"):
        parts.append(f"raciocínio {stage['effort']}")
    if stage.get("stage") == "descricao":
        parts.append(f"imagens {stage.get('images', 0)}")
    parts.append(
        f"tokens entrada {stage.get('input_tokens', 0)}, saída {stage.get('output_tokens', 0)} ({stage.get('tokens_source') or 'estimado'})"
    )
    if stage.get("stage") == "texto":
        parts.append(f"custo estimado US$ {stage.get('usd') or '0'} ({stage.get('window') or 'janela não informada'})")
    else:
        parts.append(f"free tier US$ {stage.get('usd_free') or '0'}; se fosse cobrado US$ {stage.get('usd_if_billed') or '0'}")
    if stage.get("note"):
        parts.append(str(stage["note"]))
    return " · ".join(parts)


def _gemini_choice(model: str, fallback: str) -> str:
    chosen = (model or "").strip()
    if chosen in GEMINI_MODELS:
        return chosen
    return fallback


def _gemini_usd(model: str, prompt_tokens: int, output_tokens: int) -> str:
    rates = GEMINI_MODELS.get(model) or GEMINI_MODELS[VISION_MODEL]
    paid = (Decimal(prompt_tokens) * rates["input"] + Decimal(output_tokens) * rates["output"]) / Decimal(1_000_000)
    return _money(paid)


def _text_rates(model: str, peak: bool) -> tuple[Decimal, Decimal]:
    """Cache-miss input and output, USD per million tokens, from the published table."""
    from hermes_swarm.inference.deepseek import _OFF_PEAK, _PEAK, family

    kind = family(model)
    table = _PEAK if peak else _OFF_PEAK
    _hit, miss, output = table[kind or "flash"]
    return miss, output


def _gemini_build(
    prompt: str,
    api_key: str,
    model: str,
    effort: str = "high",
    opener: Callable | None = None,
) -> tuple[str, dict[str, object]]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "systemInstruction": {
            "parts": [
                {
                    "text": (
                        "Você escreve BUILD.md curto, em português do Brasil. "
                        "Não copie senha, cartão ou asset."
                    )
                }
            ]
        },
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0,
            "thinkingConfig": {"thinkingLevel": hydrogen_thinking_level(effort)},
        },
    }
    text, pin, pout = _gemini(url, payload, api_key, opener)
    if not text.strip():
        raise UiReverseError("hydrogen reply was empty")
    return text, {
        "input_tokens": pin,
        "output_tokens": pout,
        "usd": _gemini_usd(model, pin, pout),
        "window": "free-tier",
        "from_api": pin > 0 or pout > 0,
    }


def _deepseek_build(
    prompt: str,
    api_key: str,
    model: str,
    effort: str = "high",
    transport: Any | None = None,
) -> tuple[str, dict[str, object]]:
    client = OpenAIChatClient(
        provider="deepseek",
        base_url=DEEPSEEK_BASE_URL + "/v1",
        api_key=api_key,
        transport=transport,
        cost_for=estimate_cost,
    )
    completion = client.complete(
        model=model,
        messages=[
            {"role": "system", "content": "Você escreve BUILD.md curto, em português do Brasil. Não copie senha, cartão ou asset."},
            {"role": "user", "content": prompt},
        ],
        max_tokens=4096,
        extra_body=writer_controls(effort),
    )
    usage = completion.usage
    usd = completion.estimated_cost_usd or ""
    basis = completion.cost_basis
    if usage.prompt_tokens and not usage.cache_hit_tokens and not usage.cache_miss_tokens:
        priced, basis = estimate_cost(
            model,
            Usage(
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens or usage.prompt_tokens + usage.completion_tokens,
                cache_miss_tokens=usage.prompt_tokens,
            ),
        )
        usd = priced or usd
    window = "off-peak"
    if "off-peak" in basis:
        window = "off-peak"
    elif "peak" in basis:
        window = "peak"
    return completion.content or "", {
        "input_tokens": usage.prompt_tokens,
        "output_tokens": usage.completion_tokens,
        "usd": usd,
        "window": window,
        "from_api": usage.prompt_tokens > 0 or usage.completion_tokens > 0,
    }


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


def _build_prompt(
    screens: list[dict[str, Any]],
    skipped: list[str],
    notes: str,
    logged_in_from: str,
    review: str = "",
    method_skill: str = "",
) -> str:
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
            "Revisão do fluxo (segundo modelo Gemini, sobre o JSON, sem ver as fotos de novo):",
            review or "(sem revisão)",
            "SKILL.md do método res, carregado do disco e fixado por commit:",
            method_skill or "(skill res não carregada)",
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
    seen: set[str] = set()
    named = [folder / name for name in ("notas-para-build.txt", "dataforseo-ux-map.md")]
    extras = sorted(folder.glob("*.md")) + sorted(folder.glob("*.txt"))
    for file in named + extras:
        if not file.is_file() or file.name in seen:
            continue
        seen.add(file.name)
        chunks.append(f"## {file.name}\n" + file.read_text(encoding="utf-8", errors="replace")[:20000])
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


def _read_response(request: Request, opener: Callable, api_key: str) -> tuple[str, int, int]:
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
    if not isinstance(parts, list) or not parts:
        raise UiReverseError("vision reply had no text")
    texts = [str(part.get("text") or "") for part in parts if isinstance(part, dict) and part.get("text")]
    if not texts:
        raise UiReverseError("vision reply had no text")
    usage = payload.get("usageMetadata") if isinstance(payload, dict) else None
    prompt_tokens = 0
    output_tokens = 0
    if isinstance(usage, dict):
        prompt_tokens = _count(usage.get("promptTokenCount"))
        output_tokens = _count(usage.get("candidatesTokenCount")) + _count(usage.get("thoughtsTokenCount"))
    return "\n".join(texts), prompt_tokens, output_tokens


def _count(value: object) -> int:
    return value if isinstance(value, int) and value >= 0 else 0


def _default_open(request: Request, timeout: float = 60):
    from urllib.request import urlopen

    return urlopen(request, timeout=timeout)
