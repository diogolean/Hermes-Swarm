"""Heuristic task classes.

These rules choose a slot. They do not score answer quality and they do not
call a model. Quality problems are handled later by response validation.
"""

from __future__ import annotations

import re

# Ordinary work stays on the economy slot. Media wording prefers the
# specialist slot. A small set of hard-task signals, or a long prompt, prefers
# the strong slot. Specialist is checked first so "generate an image of the
# architecture" does not get treated as a design review.
_SPECIALIST = re.compile(
    r"\b(image|images|video|videos|audio|transcribe|transcription|thumbnail|"
    r"storyboard|voiceover|tts|speech|illustration|animation)\b",
    re.IGNORECASE,
)
_STRONG = re.compile(
    r"\b(architecture|architect|root cause|security review|threat model|"
    r"prove|formal verification|race condition|deadlock|incident|"
    r"migrate the schema|postmortem)\b",
    re.IGNORECASE,
)

# Long prompts are more often multi-step. This is a budget signal, not a
# claim that the economy model is incapable of them.
_LONG_TASK_CHARS = 4000


def classify_task(task: str) -> str:
    text = task or ""
    if _SPECIALIST.search(text):
        return "specialist"
    if text.count("```") >= 2 or _STRONG.search(text) or len(text) >= _LONG_TASK_CHARS:
        return "strong"
    return "economy"
