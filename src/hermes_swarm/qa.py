"""Optional QA judge. Off by default. Secrets never enter the prompt or logs."""

from __future__ import annotations

import json
from typing import Any, Callable

from hermes_swarm.redact import redact
from hermes_swarm.skills import requested_skill_names, skill_checklist

CompleteFn = Callable[[str, list[dict[str, str]]], dict[str, Any]]


class QAError(ValueError):
    """The QA judge could not finish this turn."""


def parse_verdict(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        start = text.index("{")
        end = text.rindex("}") + 1
        payload = json.loads(text[start:end])
    except (ValueError, json.JSONDecodeError) as exc:
        raise QAError("QA reply was not JSON") from exc
    if not isinstance(payload, dict):
        raise QAError("QA reply was not JSON")
    verdict = str(payload.get("verdict") or "").strip().lower()
    if verdict in {"approve", "aprovar"}:
        verdict = "approve"
    elif verdict in {"review", "revisar"}:
        verdict = "review"
    else:
        raise QAError("QA verdict must be approve or review")
    scores = payload.get("scores") if isinstance(payload.get("scores"), dict) else {}
    errors = payload.get("errors") if isinstance(payload.get("errors"), list) else []
    unsupported = payload.get("unsupported_claims") or payload.get("afirmações sem evidência") or []
    if not isinstance(unsupported, list):
        unsupported = [str(unsupported)]
    cleaned_errors = []
    for item in errors:
        if isinstance(item, dict):
            evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
            cleaned_errors.append(
                {
                    "issue": str(item.get("issue") or item.get("erro") or "")[:400],
                    "evidence": {
                        "file": str(evidence.get("file") or evidence.get("arquivo") or "")[:200],
                        "excerpt": str(evidence.get("excerpt") or evidence.get("trecho") or "")[:400],
                    },
                }
            )
        elif item:
            cleaned_errors.append({"issue": str(item)[:400], "evidence": {"file": "", "excerpt": ""}})
    return {
        "verdict": verdict,
        "scores": {str(key)[:80]: _score(value) for key, value in scores.items()},
        "errors": cleaned_errors[:20],
        "unsupported_claims": [str(item)[:400] for item in unsupported[:20]],
        "raw": payload,
    }


def judge_prompt(request: str, reply: str, files: list[str], checklist: str) -> str:
    names = ", ".join(files[:24]) if files else "(none)"
    return "\n".join(
        [
            "You are the QA judge. Return JSON only.",
            "Schema:",
            '{"scores": {"criterion": 0-10}, "errors": [{"issue": "", "evidence": {"file": "", "excerpt": ""}}],'
            ' "unsupported_claims": [], "verdict": "approve"|"review"}',
            "verdict review means the principal must correct. approve means ship as-is.",
            "Every error needs evidence: a file name or a short excerpt. Flag claims with no evidence.",
            "Operator request:",
            request,
            "Principal reply:",
            reply,
            "Input files:",
            names,
            "Skill checklist:",
            checklist or "(none)",
        ]
    )


def correction_prompt(request: str, reply: str, verdict: dict[str, Any]) -> str:
    return "\n".join(
        [
            "Correct your previous reply once. Keep what the QA judge approved.",
            "Fix each error using the cited evidence. Do not invent files.",
            "Original request:",
            request,
            "Your previous reply:",
            reply,
            "QA JSON:",
            json.dumps({key: verdict[key] for key in ("verdict", "scores", "errors", "unsupported_claims")}, ensure_ascii=False),
        ]
    )


def run_qa_turn(
    *,
    request: str,
    reply: str,
    principal: str,
    qa_model: str,
    rounds: int,
    files: list[str],
    skill_text: str,
    complete: CompleteFn,
    secrets: list[str] | None = None,
    on_phase: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    if principal == qa_model:
        raise QAError("principal and QA cannot be the same model")
    checklist = skill_checklist(skill_text)
    used_rounds = 1 if rounds < 1 else min(int(rounds), 2)
    steps: list[dict[str, Any]] = []
    current = reply
    last_verdict: dict[str, Any] | None = None
    changed = ""
    for index in range(used_rounds):
        if on_phase:
            on_phase("evaluating", qa_model)
        judged = complete(qa_model, [{"role": "user", "content": judge_prompt(request, current, files, checklist)}])
        steps.append(_step("qa", qa_model, judged, secrets))
        last_verdict = parse_verdict(str(judged.get("text") or ""))
        if last_verdict["verdict"] != "review" or index > 0:
            break
        if on_phase:
            on_phase("correcting", principal)
        corrected = complete(
            principal,
            [{"role": "user", "content": correction_prompt(request, current, last_verdict)}],
        )
        steps.append(_step("correction", principal, corrected, secrets))
        changed = str(corrected.get("text") or "").strip()
        current = changed or current
        break
    if last_verdict is None:
        raise QAError("QA produced no verdict")
    return {
        "reply": current,
        "original": reply,
        "changed": changed,
        "verdict": last_verdict,
        "steps": steps,
        "skill": ",".join(requested_skill_names(request)) or "",
    }


def format_qa_footer(result: dict[str, Any], principal: str, qa_model: str) -> str:
    verdict = result.get("verdict") or {}
    label = "approve" if verdict.get("verdict") == "approve" else "review"
    scores = verdict.get("scores") or {}
    score_line = ", ".join(f"{key} {value}" for key, value in scores.items()) or "—"
    errors = verdict.get("errors") or []
    error_lines = []
    for item in errors:
        evidence = item.get("evidence") or {}
        where = evidence.get("file") or evidence.get("excerpt") or ""
        error_lines.append(f"- {item.get('issue')}" + (f" ({where})" if where else ""))
    unsupported = verdict.get("unsupported_claims") or []
    step_lines = []
    for step in result.get("steps") or []:
        cost = step.get("cost") or ""
        tokens = step.get("tokens") or {}
        token_bit = ""
        if tokens.get("prompt") or tokens.get("completion"):
            token_bit = f" · {int(tokens.get('prompt') or 0)}/{int(tokens.get('completion') or 0)} tok"
        cost_bit = f" · {cost}" if cost else ""
        step_lines.append(f"- {step.get('name')} {step.get('model')}{token_bit}{cost_bit}")
    parts = [
        f"Judge ({qa_model}): {label}",
        f"Principal: {principal}",
        f"Scores: {score_line}",
    ]
    if error_lines:
        parts.append("Issues:")
        parts.extend(error_lines)
    if unsupported:
        parts.append("Unsupported claims:")
        parts.extend(f"- {item}" for item in unsupported)
    if result.get("changed"):
        parts.append("Changes: the principal rewrote the reply after the judge review.")
    if step_lines:
        parts.append("Steps:")
        parts.extend(step_lines)
    return "\n".join(parts)


def _step(name: str, model: str, result: dict[str, Any], secrets: list[str] | None) -> dict[str, Any]:
    tokens = result.get("tokens") if isinstance(result.get("tokens"), dict) else {}
    return {
        "name": name,
        "model": model,
        "tokens": {
            "prompt": int(tokens.get("prompt") or tokens.get("prompt_tokens") or 0),
            "completion": int(tokens.get("completion") or tokens.get("completion_tokens") or 0),
        },
        "cost": redact(str(result.get("cost") or ""), extra=secrets or []),
    }


def _score(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number < 0:
        return 0.0
    if number > 10:
        return 10.0
    return number
