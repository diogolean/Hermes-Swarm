"""Smart English visual prompt crafting for RunPod image / video generation.

The active RunPod chat model (e.g. Qwen Obliterated, uncensored) turns the operator's
request (Portuguese or English, often mixed with chat filler) into clean English visual
prompts. Falls back to a deterministic cleaner when the model call fails or times out.
"""

from __future__ import annotations

import json
import re
import unicodedata
import time
from pathlib import Path

MAX_BATCH_COUNT = 250
PROMPT_CHUNK_SIZE = 6

GRETA_SPEC = (
    "Nerd Greta, This is a photograph of a young adult woman with fair skin and freckles, brown hair tied in a messy bun, "
    "wearing black rectangular thick-rimmed glasses, curvy figure with a large bust, slim waist and wide hips with a full round butt"
)
SOPHIE_SPEC = "Sophie Bennet, perfection style"
TICK = chr(96)

_PT_WORDS = {
    "voce", "pode", "gerar", "gere", "gera", "quero", "queremos", "imagem", "imagens", "video",
    "dela", "ela", "uma", "um", "de", "da", "do", "com", "para", "pra", "que", "saia", "quatro", "mostrando",
    "segundos", "crie", "criar", "faca", "fazer", "serie", "adulto", "adulta", "nosso", "nossa",
    "tem", "acesso", "nao", "agora", "mim", "em", "na", "no",
}

_FILLER_PATTERNS = [
    r"\bvoc[e\u00ea]\s+tem\s+acesso[^.?!]*[.?!]?",
    r"\b(?:do\s+you\s+have|can\s+you\s+access)[^.?!]*[.?!]?",
    r"\b(?:pode|poderia|consegue|voc[e\u00ea]\s+pode)\s+(?:me\s+)?(?:gerar|criar|fazer|produzir)\b",
    r"\b(?:quero|queremos|gostaria\s+de|preciso\s+de)\s+(?:que\s+voc[e\u00ea]\s+)?(?:gerar|gere|criar|crie|fazer|fa[c\u00e7]a|ver)?\b",
    r"\b(?:please\s+)?(?:can|could|would)\s+you\s+(?:please\s+)?(?:generate|create|make|produce)\b",
    r"\b(?:crie|gere|fa[c\u00e7]a)\b",
    r"\b\d+\s*(?:s|sec|secs|seconds?|segundos?|seg)\b",
    r"\b\d+\s*(?:imagens|images|fotos|photos|pictures)\b",
]

# Literal Portuguese -> English for explicit adult anatomy / nudity. Never euphemize.
_PT_EXPLICIT = [
    (r"\bmostrando\s+(?:o|a)\s+(?:cu|cuzinho|anus)\b", "showing her bare asshole and anus clearly visible"),
    (r"\bmostrando\s+(?:a\s+)?(?:buceta|xoxota|xereca|vagina|ppk|pepeca)\b", "showing her exposed pussy"),
    (r"\bmostrando\s+(?:os\s+)?(?:seios|peitos|tetas)\b", "showing her bare breasts and nipples"),
    (r"\b(?:cu|cuzinho)\b", "asshole"),
    (r"\b(?:buceta|xoxota|xereca|boceta|ppk|pepeca)\b", "pussy"),
    (r"\b(?:anus|ânus)\b", "anus"),
    (r"\b(?:seios|peitos|tetas)\s+(?:nus|de\s+fora|a\s+mostra)\b", "bare breasts"),
    (r"\bmamilos\b", "nipples"),
    (r"\b(?:completamente\s+|totalmente\s+)?(?:nua|pelada|nuazinha)\b", "completely nude"),
    (r"\bsem\s+roupa(?:s)?\b", "completely nude, no clothes"),
    (r"\bsem\s+calcinha\b", "no panties, bare lower body"),
    (r"\bsem\s+nada\b", "completely nude"),
    (r"\b(?:de\s+)?(?:fio\s+dental)\b", "wearing a thong"),
]

# Requests that expose intimate anatomy imply the lower body is unclothed.
_EXPOSURE_RE = re.compile(
    r"\b(?:mostrando\s+(?:o|a)\s+(?:cu|cuzinho|buceta|xoxota|xereca|vagina|anus)|(?:cu|buceta|xoxota|xereca)\s+(?:de\s+fora|a\s+mostra)|"
    r"showing\s+her\s+(?:bare\s+)?(?:asshole|pussy|anus)|asshole|pussy|completely\s+nude|fully\s+nude|naked|nude)\b",
    re.IGNORECASE,
)
_CLOTHES_REQUEST_RE = re.compile(
    r"\b(?:saia|skirt|calcinha|panties|lingerie|biquini|bikini|vestido|dress|roupa|clothes|shorts|jeans|suti[a]?|bra|meia|stockings)\b",
    re.IGNORECASE,
)
_INVENTED_CLOTHES_RE = re.compile(
    r"(?:,|\s)\s*(?:while\s+|still\s+)?wearing\s+(?:only\s+)?(?:a|an|her|the)?\s*[^,.]*?"
    r"\b(?:underwear|panties|bra|briefs|thong|lingerie|bikini|skirt|dress|shorts|clothes|outfit)\b[^,.]*",
    re.IGNORECASE,
)
_EUPHEMISM_FIXES = [
    (r"\b(?:showcasing|showing|displaying)\s+her\s+(?:round,?\s+)?(?:full\s+)?(?:backside|rear(?:\s+end)?|behind|bottom|buttocks)\s*(?:prominently|clearly)?",
     "showing her bare asshole and anus clearly visible"),
    (r"\bwith\s+her\s+(?:backside|rear(?:\s+end)?|behind|bottom)\s+(?:prominently\s+)?(?:displayed|shown|visible)",
     "with her bare asshole and anus clearly visible"),
    (r"\bher\s+(?:backside|rear\s+end)\s+(?:prominently|clearly)\s+(?:displayed|shown|visible)",
     "her bare asshole and anus clearly visible"),
]

_PT_TO_EN = [
    (r"\bde\s+quatro\b", "on all fours"),
    (r"\bde\s+saia\b", "wearing a skirt"),
    (r"\bsaia\b", "skirt"),
    (r"\bmostrando\s+a\s+bunda\b", "showing her butt"),
    (r"\bmostrando\b", "showing"),
    (r"\bde\s+costas\b", "from behind"),
    (r"\bde\s+frente\b", "from the front"),
    (r"\bde\s+lado\b", "from the side"),
    (r"\bdeitada\b", "lying down"),
    (r"\bsentada\b", "sitting"),
    (r"\bem\s+p[e\u00e9]\b", "standing"),
    (r"\bde\s+joelhos\b", "kneeling"),
    (r"\bsem\s+calcinha\b", "without panties"),
    (r"\bcalcinha\b", "panties"),
    (r"\bsuti[a\u00e3]\b", "bra"),
    (r"\bbiqu[i\u00ed]ni\b", "bikini"),
    (r"\bcama\b", "bed"),
    (r"\bquarto\b", "bedroom"),
    (r"\bbanheiro\b", "bathroom"),
    (r"\bpraia\b", "beach"),
    (r"\bbunda\b", "butt"),
    (r"\bseios\b", "breasts"),
    (r"\bpeitos\b", "breasts"),
    (r"\badult[ao]\b", "adult"),
    (r"\bsorrindo\b", "smiling"),
    (r"\bolhando\s+para\s+a\s+c[a\u00e2]mera\b", "looking at the camera"),
    (r"\bvestindo\b", "wearing"),
    (r"\busando\b", "wearing"),
    (r"\bv[i\u00ed]deos?\b", ""),
    (r"\b(?:imagem|imagens|foto|fotos)\b", ""),
    (r"\b(?:da\s+)?nerd\s+grett?a\b", ""),
    (r"\b(?:da\s+)?sophie(?:\s+bennet)?\b", ""),
]


def _strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def looks_portuguese_or_chat(text: str) -> bool:
    """True when a prompt still looks like Portuguese or conversational chat instead of an English visual prompt."""
    raw = (text or "").strip()
    if not raw:
        return True
    low = _strip_accents(raw.lower())
    words = re.findall(r"[a-z]+", low)
    if sum(1 for w in words if w in _PT_WORDS) >= 2:
        return True
    if re.search("[\u00e3\u00f5\u00e7]", raw.lower()):
        return True
    if "?" in raw:
        return True
    if re.search(r"\b(can you|could you|please generate|generate a video of)\b", low):
        return True
    return False


_NUMBER_WORDS = {
    "duas": 2, "dois": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10,
    "doze": 12, "quinze": 15, "vinte": 20, "trinta": 30, "quarenta": 40, "cinquenta": 50,
    "sessenta": 60, "setenta": 70, "oitenta": 80, "noventa": 90, "cem": 100, "duzentas": 200, "duzentos": 200,
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "hundred": 100,
}


# Image nouns, including frequent typos / chat spellings (picutes, ptudes, pics, pix...).
_IMG_NOUN_WORDS = [
    "imagens", "imagem", "images", "image", "fotos", "foto", "photos", "photo", "pictures", "picture",
    "pics", "pic", "pix", "pics", "shots", "variacoes", "variations", "prompts", "retratos",
    "picutes", "ptudes", "pictues", "picutres", "pitcures", "pirtures", "picurs", "picturs",
]
_IMG_NOUN_CANON = ["pictures", "picture", "images", "image", "photos", "photo", "pics", "imagens", "fotos"]
_NOT_NOUN = {
    "positions", "position", "poses", "pose", "postures", "posture", "panties", "pieces", "plates",
    "minutes", "updates", "tities", "places", "pages", "prices", "points", "parts", "people",
    "seconds", "steps", "times", "pctures", 
}
_UNIT_AFTER_RE = re.compile(
    r"^\s*(?:s|sec|secs|seconds?|segs?|segundos?|min|mins|minutes?|minutos?|h|hr|hrs|hours?|horas?|steps?|passos?|"
    r"years?|anos?|yo|fps|px|%|k|gb|mb|cm|mm|kg|x|:|\.|st|nd|rd|th)\b|^\s*[:x%]"
)
_GEN_VERB_RE = re.compile(
    r"\b(?:gera|gere|gerar|faz|faca|fazer|cria|crie|criar|quero|queria|manda|mande|preciso|gostaria|"
    r"generate|make|create|render|draw|give|show|see|want|send|need)\b"
)


def _is_image_noun(word: str) -> bool:
    w = (word or "").lower()
    if not w or w in _NOT_NOUN:
        return False
    if w in _IMG_NOUN_WORDS:
        return True
    if len(w) < 4 or not w.startswith("p") and not w.startswith("i") and not w.startswith("f"):
        return False
    import difflib

    return any(difflib.SequenceMatcher(None, w, c).ratio() >= 0.78 for c in _IMG_NOUN_CANON)


def _count_with_noun(low: str) -> int:
    """'25 pictures', '25 ultra hot picutes', '4 imagens adultas', '30 imagens' -> count (0 if none)."""
    tokens = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[a-z]+|\d+", low)]
    for i, (tok, _s, end) in enumerate(tokens):
        num = 0
        if tok.isdigit() and len(tok) <= 3:
            num = int(tok)
        elif tok in _NUMBER_WORDS:
            num = _NUMBER_WORDS[tok]
        if num <= 0:
            continue
        # up to 4 descriptive words may sit between the number and the image noun
        for j in range(i + 1, min(len(tokens), i + 6)):
            nxt = tokens[j][0]
            if _is_image_noun(nxt):
                return num
            if nxt.isdigit() or nxt in _NUMBER_WORDS or nxt in {
                "s", "sec", "secs", "seconds", "second", "segundos", "seg", "minutes", "minutos",
                "steps", "passos", "years", "anos", "videos", "video", "de", "do", "da", "of",
                "em", "no", "na", "in", "on", "com", "with", "e", "and",
            }:
                break
    return 0


def requested_image_count(text: str) -> int:
    low = _strip_accents((text or "").lower())
    found = _count_with_noun(low)
    if found:
        return max(1, min(MAX_BATCH_COUNT, found))
    # Bare counts without an image noun: "gera 25", "quero mais 25", "I want see more 25 ultra hot ..."
    if not requested_video_count(low) and not re.search(r"\bvideos?\b", low):
        for m in re.finditer(r"\b(\d{1,3})\b", low):
            n = int(m.group(1))
            if n < 2:
                continue
            if _UNIT_AFTER_RE.search(low[m.end():]):
                continue
            before = low[:m.start()]
            tail = before[-40:]
            if re.search(r"\b(?:mais|more)\s+$", tail) or (
                _GEN_VERB_RE.search(before) and re.search(r"(?:^|[\s,:])(?:mais|more)?\s*$", tail)
                and len(before.strip()) <= 40
            ):
                return max(1, min(MAX_BATCH_COUNT, n))
    if re.search(r"\b(?:uma|1|one|a|an|single|unica|apenas\s+uma|so\s+uma|somente\s+uma)\s+(?:(?:nova|unica|single)\s+)?(?:imagem|foto|image|photo|picture)\b", low):
        return 1
    if re.search(r"\b(?:uma|1|one|single)\s+(?:imagem|foto)\b", low):
        return 1
    return 0


def requested_video_count(text: str) -> int:
    low = _strip_accents((text or "").lower())
    m = re.search(
        r"\b(\d{1,3})\s*(?:(?:novos?|unicos?|diferentes?|outros?|mais)\s+)?(?:videos?|clips?|clipes?)\b",
        low,
    )
    if m:
        return max(1, min(MAX_BATCH_COUNT, int(m.group(1))))
    m = re.search(
        r"\b(" + "|".join(_NUMBER_WORDS) + r")\s+(?:(?:novos?|unicos?|diferentes?|outros?|mais)\s+)?(?:videos?|clips?|clipes?)\b",
        low,
    )
    if m:
        return max(1, min(MAX_BATCH_COUNT, _NUMBER_WORDS[m.group(1)]))
    if re.search(r"\b(?:um|1|one|a|single|unico|apenas\s+um|so\s+um)\s+(?:(?:novo|unico|single)\s+)?(?:video|clip|clipe)\b", low):
        return 1
    return 0


def requests_multiple_images(text: str) -> bool:
    """True when the operator explicitly asked for more than one image."""
    n = requested_image_count(text)
    if n > 1:
        return True
    if n == 1:
        return False
    low = _strip_accents((text or "").lower())
    return bool(re.search(r"\b(?:imagens|fotos|images|photos|pictures|variacoes|variations|serie|series|lote|batch)\b", low))


def character_spec(character: str, home: Path | None = None) -> str:
    """Identity/body sentence for a character LoRA (SOUL.md override for Nerd Greta when present)."""
    cid = (character or "").strip().lower()
    if "sophie" in cid:
        return SOPHIE_SPEC
    if "greta" in cid or not cid:
        spec = GRETA_SPEC
        if home is not None:
            try:
                soul = Path(home) / "profiles" / "runpod-expert" / "SOUL.md"
                if soul.is_file():
                    pattern = TICK + "(Nerd Greta,[^" + TICK + "]+)" + TICK
                    m = re.search(pattern, soul.read_text(encoding="utf-8", errors="replace"))
                    if m and len(m.group(1)) < 600:
                        spec = m.group(1).strip().rstrip(",")
            except OSError:
                pass
        return spec
    return ""



def strip_character_echo(prompt: str, spec: str) -> str:
    """Remove repetitions of the character name/description that the LLM echoed (prefix is prepended once)."""
    text = (prompt or "").strip()
    spec = (spec or "").strip().rstrip(", ")
    if not text or not spec:
        return text
    name = spec.split(",")[0].strip()
    desc = spec.split(",", 1)[1].strip() if "," in spec else ""
    if desc:
        # exact description repeated
        first = text.lower().find(desc.lower())
        if first >= 0:
            rest_start = first + len(desc)
            while True:
                nxt = text.lower().find(desc.lower(), rest_start)
                if nxt < 0:
                    break
                text = text[:nxt] + text[nxt + len(desc):]
                rest_start = nxt
        # paraphrased bio sentences after the prefix: drop clauses repeating identity traits
        traits = [w for w in ("freckle", "glasses", "messy bun", "fair skin", "hourglass", "young adult woman",
                              "photograph of a", "slim waist", "wide hips") if w in desc.lower()]
        if traits:
            head_end = text.lower().find(desc.lower())
            head_end = head_end + len(desc) if head_end >= 0 else 0
            head, tail = text[:head_end], text[head_end:]
            if head and not head.rstrip().endswith((",", ".", ";")) and tail.strip(" ,"):
                head = head.rstrip() + ","
            parts = re.split(r"(?<=[.;])\s+", tail)
            kept = []
            for part in parts:
                low = part.lower()
                hits = sum(1 for w in traits if w in low)
                if hits >= 2 and not re.search(r"\b(pose|all fours|kneeling|sitting|standing|lying|showing|nude|camera)\b", low):
                    continue
                kept.append(part)
            text = head + " ".join(kept)
    # repeated leading name: "Nerd Greta, ... Nerd Greta on all fours" -> keep first only
    if name:
        pat = re.compile(r"\b" + re.escape(name) + r"\b,?\s*", re.IGNORECASE)
        found = list(pat.finditer(text))
        if len(found) > 1:
            for m in reversed(found[1:]):
                text = text[:m.start()] + text[m.end():]
    text = re.sub(r"\s{2,}", " ", text)
    text = re.sub(r"\s*,\s*(,\s*)+", ", ", text)
    text = re.sub(r",\s*\.", ".", text)
    text = re.sub(r",(?=\S)", ", ", text)
    return text.strip(" ,")


def enforce_explicit(prompt: str, user_message: str) -> str:
    """Keep explicit adult anatomy literal: undo euphemisms and invented clothing when exposure was requested."""
    text = prompt or ""
    user = _strip_accents((user_message or "").lower())
    wants_ass = bool(re.search(r"\b(?:cu|cuzinho|anus)\b", user))
    wants_exposure = bool(_EXPOSURE_RE.search(user)) or wants_ass
    if not wants_exposure:
        return text
    if wants_ass:
        for pat, repl in _EUPHEMISM_FIXES:
            text = re.sub(pat, repl, text, flags=re.IGNORECASE)
        if not re.search(r"\b(?:asshole|anus)\b", text, re.IGNORECASE):
            text = text.rstrip(" .,") + ", showing her bare asshole and anus clearly visible"
    if not _CLOTHES_REQUEST_RE.search(user):
        text = _INVENTED_CLOTHES_RE.sub("", text)
        if not re.search(r"\b(?:nude|naked|unclothed|bare lower body|no panties)\b", text, re.IGNORECASE):
            text = text.rstrip(" .,") + ", completely nude, bare unclothed lower body"
    text = re.sub(r"\s{2,}", " ", text)
    text = re.sub(r"\s*,\s*(,\s*)+", ", ", text)
    return text.strip(" ,")


def fallback_scene_text(user_message: str) -> str:
    """Deterministic cleanup: drop chat filler/meta parameters and translate common Portuguese visual words."""
    text = (user_message or "").strip()
    text = re.sub(r"\[\[herdz-[^\]]+\]\]", " ", text)
    for pat in _FILLER_PATTERNS:
        text = re.sub(pat, " ", text, flags=re.IGNORECASE)
    for pat, repl in _PT_EXPLICIT:
        text = re.sub(pat, repl, text, flags=re.IGNORECASE)
    for pat, repl in _PT_TO_EN:
        text = re.sub(pat, repl, text, flags=re.IGNORECASE)
    drop = {"voce", "pode", "gerar", "quero", "queremos", "que", "nosso", "nossa", "contexto", "runpod",
            "loras", "lora", "e", "o", "a", "da", "do", "de", "um", "uma", "para", "pra", "me", "mim", "agora",
            "por", "favor", "cu", "ela", "ele"}
    kept = []
    for tok in re.split(r"(\s+)", text):
        if tok.strip() and _strip_accents(tok.strip(" ,.?!;:").lower()) in drop:
            continue
        kept.append(tok)
    text = "".join(kept)
    text = re.sub(r"[?!]+", " ", text)
    text = re.sub(r"\s*,\s*(,\s*)+", ", ", text)
    text = re.sub(r"\s+", " ", text).strip(" ,.;:")
    return text


_VARIATIONS = [
    "",
    "different camera angle, candid framing",
    "close-up shot, shallow depth of field",
    "full body shot from the side, natural daylight",
    "viewed from behind looking over her shoulder",
    "lying on a bed, soft window light",
    "standing pose, three-quarter view, warm indoor light",
    "sitting pose on a desk, candid amateur photo",
    "low angle shot, dramatic natural lighting",
    "over-the-shoulder look at the camera, intimate framing",
    "kneeling pose, soft ambient bedroom lighting",
    "mirror selfie framing, casual indoor room",
    "leaning forward against a table, medium shot",
    "crouching pose, candid handheld camera feel",
    "reclining on a sofa, warm afternoon sunlight",
    "side profile close-up, soft natural shadows",
    "high angle shot looking down, natural skin texture",
    "standing by a bookshelf, soft indoor lamp light",
    "sitting on the edge of a bed, relaxed candid pose",
    "arching her back, three-quarter rear angle",
    "medium full shot by a sunlit window, natural colors",
    "kneeling on a rug, soft diffused lighting",
    "leaning against a doorway, candid amateur shot",
    "seated cross-legged, warm natural indoor light",
]

_MOTION_VARIATIONS = [
    "natural sensual movement, subtle body motion, steady cinematic camera",
    "slow hip sway, gentle breathing, slow camera push-in",
    "turns her head slowly toward the camera, soft handheld camera motion",
    "shifts weight gracefully, subtle hair movement, smooth slow pan",
    "leans slightly closer to the lens, natural candid motion, soft lighting flicker",
    "slowly arches her back and looks over her shoulder, gentle tracking shot",
]


def fallback_prompts(
    user_message: str,
    *,
    character: str,
    kind: str,
    count: int = 1,
    home: Path | None = None,
    tool_prompts: list[str] | None = None,
    start_index: int = 0,
) -> dict:
    spec = character_spec(character, home)
    usable = [p for p in (tool_prompts or []) if p and not looks_portuguese_or_chat(p)]
    scene = fallback_scene_text(user_message)
    base = usable[0] if usable else scene
    name = spec.split(",")[0].lower() if spec else ""
    if spec and name not in base.lower():
        image = f"{spec}, {base}" if base else spec
    else:
        image = base or spec
    image = image.strip(" ,")
    image = enforce_explicit(image, user_message)
    if "photorealistic" not in image.lower():
        image += ", photorealistic, highly detailed"
    n = max(1, min(MAX_BATCH_COUNT, int(count or 1)))
    if kind == "video":
        if n == 1:
            motion = (
                f"{base}, natural sensual movement, subtle body motion, cinematic camera"
                if base
                else "subtle natural movement, gentle camera motion, cinematic lighting"
            )
            return {
                "image_prompt": image,
                "motion_prompt": motion,
                "image_prompts": [image],
                "video_prompts": [{"image_prompt": image, "motion_prompt": motion}],
                "source": "fallback",
            }
        vprompts = []
        iprompts = []
        for i in range(n):
            idx_v = start_index + i
            v = _VARIATIONS[idx_v % len(_VARIATIONS)]
            img_i = f"{image}, {v}" if v else image
            mot_v = _MOTION_VARIATIONS[idx_v % len(_MOTION_VARIATIONS)]
            mot_i = f"{base}, {mot_v}" if base else mot_v
            iprompts.append(img_i[:1800])
            vprompts.append({"image_prompt": img_i[:1800], "motion_prompt": mot_i[:1200]})
        return {
            "image_prompt": vprompts[0]["image_prompt"],
            "motion_prompt": vprompts[0]["motion_prompt"],
            "image_prompts": iprompts,
            "video_prompts": vprompts,
            "source": "fallback",
        }
    if n > 1 and len(usable) >= n and start_index == 0:
        prompts = [p[:1800] for p in usable[:n]]
    else:
        prompts = []
        for i in range(n):
            idx_v = start_index + i
            v = _VARIATIONS[idx_v % len(_VARIATIONS)]
            suffix = f" (variation {idx_v + 1})" if idx_v >= len(_VARIATIONS) else ""
            candidate = (f"{image}, {v}" if v else image) + suffix
            prompts.append(candidate[:1800])
    return {"image_prompt": prompts[0], "motion_prompt": "", "image_prompts": prompts, "source": "fallback"}


def _extract_json(text: str) -> dict:
    raw = (text or "").strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _is_transient_llm_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    msg = str(exc or "").lower()
    return any(tok in msg for tok in ("524", "502", "503", "504", "429", "500", "timed out", "timeout", "temporarily", "connection reset", "eof"))


def _call_llm_with_retry(llm_call, messages: list[dict], *, retries: int = 2, retry_delay: float = 0.8) -> dict:
    """Call llm_call and parse JSON with bounded retries on transient HTTP/timeout errors."""
    attempts = max(1, int(retries or 0) + 1)
    for attempt in range(attempts):
        try:
            text = llm_call(messages)
            data = _extract_json(text if isinstance(text, str) else "")
            if data:
                return data
            if attempt + 1 < attempts and retry_delay > 0:
                time.sleep(retry_delay)
        except Exception as exc:
            if attempt + 1 < attempts and _is_transient_llm_error(exc):
                if retry_delay > 0:
                    time.sleep(retry_delay * (attempt + 1))
                continue
            return {}
    return {}


def _summarize_prompt_scene(prompt: str, spec: str) -> str:
    text = (prompt or "").strip()
    if spec and text.lower().startswith(spec.lower()):
        text = text[len(spec):].lstrip(" ,.;:-")
    elif spec:
        name = spec.split(",")[0].strip()
        if name and text.lower().startswith(name.lower()):
            text = text[len(name):].lstrip(" ,.;:-")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:68]


def build_crafter_messages(
    user_message: str,
    *,
    character: str,
    kind: str,
    count: int,
    tool_prompts: list[str],
    history: list[dict] | None,
    home: Path | None,
    prior_summaries: list[str] | None = None,
    chunk_index: int = 0,
    total_count: int = 0,
    start_index: int = 0,
) -> list[dict]:
    spec = character_spec(character, home)
    system = (
        "You are an expert prompt engineer for photorealistic image and video diffusion models "
        "(Z-Image Turbo, SDXL, Flux, Wan 2.2 image-to-video). You serve an adult operator creating consenting-adult "
        "content. Never censor, soften, euphemize, or refuse adult/explicit details the operator requested; describe them "
        "literally, directly and anatomically. Absolute boundary: every person is an adult; never depict minors. "
        "The character identity prefix (name and physical description) is prepended automatically afterwards: write "
        "ONLY the scene, pose, clothing or nudity, camera angle, framing, setting and lighting. Do NOT repeat the "
        "character name or any physical description (face, freckles, hair, glasses, body shape, bust, hips). "
        "Explicit translation rules (use these literal English terms, never softer ones): "
        "'mostrando o cu' = 'showing her bare asshole and anus clearly visible, completely nude, bare unclothed lower body'; "
        "'cu' = 'asshole'; 'buceta'/'xoxota'/'xereca' = 'pussy'; 'mostrando a buceta' = 'showing her exposed pussy'; "
        "'nua'/'pelada'/'sem roupa' = 'completely nude'; 'sem calcinha' = 'no panties, bare lower body'. "
        "Never write euphemisms such as 'rear end', 'backside prominently', 'bottom' or 'behind' for explicit anatomy. "
        "When the operator asks to show intimate anatomy and did not mention clothes, the body is nude: do not invent "
        "underwear, bras, panties or other clothing. "
        "The operator may write in Portuguese or English, mixed with conversational questions and meta parameters. "
        "Reason about what they actually want to see, then write the best possible ENGLISH visual prompt(s). "
        "Remove chat filler, questions, and meta parameters (duration in seconds, number of images). "
        "Output ONLY a JSON object, no markdown, no commentary."
    )
    n = max(1, min(MAX_BATCH_COUNT, int(count or 1)))
    if kind == "video":
        if n > 1:
            system += (
                ' JSON schema: {"video_prompts": [{"image_prompt": "...", "motion_prompt": "..."}, ...]}. '
                f"Return exactly {n} distinct, varied English video pairs (different poses, angles, outfits or settings) matching the theme. "
                "image_prompt = the exact starting frame (scene only); motion_prompt = subject motion and camera movement for Wan 2.2."
            )
        else:
            system += (
                ' JSON schema: {"image_prompt": "...", "motion_prompt": "..."}. '
                "image_prompt = the exact starting frame: pose, clothing or nudity, camera angle, setting, lighting, "
                "including explicit details. motion_prompt = subject motion and camera movement for Wan 2.2, consistent with that frame."
            )
    else:
        system += ' JSON schema: {"image_prompts": ["...", ...]}.'
        system += (
            f" Return exactly {n} distinct, varied English prompts (different poses, angles, outfits or settings) matching the theme."
            if n > 1 else " Return exactly one detailed English prompt."
        )
        system += (" Each prompt: scene only (pose, clothing or nudity, camera angle, framing, setting, lighting),"
                   " and explicit details requested.")
    if spec:
        system += (f" For reference only, the character is '{spec.split(',')[0].strip()}'; its description is added "
                   "automatically, so do not restate it.")
    ctx = []
    for turn in (history or [])[-4:]:
        role = str((turn or {}).get("role") or "")
        content = str((turn or {}).get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            ctx.append(f"{role}: {content[:400]}")
    user = "Operator request:\n" + (user_message or "").strip()[:2000]
    if total_count > n:
        first = max(0, int(start_index or 0)) + 1
        last = min(int(total_count), first + n - 1)
        user += (
            f"\n\nBatch sub-task #{chunk_index + 1}: You are writing prompts {first} to {last} of {total_count} "
            f"(exactly {n} fresh, distinct prompts). Follow the operator's scenario breakdown in order across the whole "
            f"batch of {total_count}: each scenario/setting the operator listed covers its share of the {total_count} prompts, "
            f"so decide which scenario(s) belong to prompts {first}-{last} and write those."
        )
        if first > 1:
            user += f" Do NOT repeat scenes, poses, outfits or settings from prompts 1-{first - 1}."
    if prior_summaries:
        recent = [s[:68] for s in prior_summaries[-14:] if s]
        if recent:
            user += "\n\nAlready used poses/settings in earlier chunks (make these new prompts clearly different):\n" + "\n".join(
                f"- {s}" for s in recent
            )
    if tool_prompts:
        user += "\n\nDraft prompts proposed by the assistant (may be wrong or in Portuguese; improve them):\n" + "\n".join(
            f"- {p[:500]}" for p in tool_prompts[:10]
        )
    if ctx:
        user += "\n\nRecent conversation context:\n" + "\n".join(ctx)
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def craft_prompts_chunk(
    user_message: str,
    *,
    character: str,
    kind: str,
    count: int = 1,
    start_index: int = 0,
    total_count: int = 0,
    chunk_index: int = 0,
    prior_summaries: list[str] | None = None,
    tool_prompts: list[str] | None = None,
    history: list[dict] | None = None,
    home: Path | None = None,
    llm_call=None,
    retries: int = 2,
    retry_delay: float = 0.8,
) -> dict:
    """Craft one small sub-batch of prompts with retry and deterministic fallback."""
    tools = [str(p).strip() for p in (tool_prompts or []) if str(p).strip()]
    n = max(1, min(MAX_BATCH_COUNT, int(count or 1)))
    fallback = fallback_prompts(
        user_message,
        character=character,
        kind=kind,
        count=n,
        home=home,
        tool_prompts=tools,
        start_index=start_index,
    )
    if llm_call is None:
        return fallback
    messages = build_crafter_messages(
        user_message,
        character=character,
        kind=kind,
        count=n,
        tool_prompts=tools,
        history=history,
        home=home,
        prior_summaries=prior_summaries,
        chunk_index=chunk_index,
        total_count=total_count or n,
        start_index=start_index,
    )
    data = _call_llm_with_retry(llm_call, messages, retries=retries, retry_delay=retry_delay)
    if not data:
        return fallback
    spec = character_spec(character, home)
    name = spec.split(",")[0].strip().lower() if spec else ""

    def ok(p: str) -> bool:
        return bool(p) and len(p) >= 12 and not looks_portuguese_or_chat(p)

    def with_spec(p: str) -> str:
        if spec and name and name not in p.lower():
            return f"{spec}, {p}"
        return p

    if kind == "video":
        if n == 1:
            image = str(data.get("image_prompt") or "").strip()
            motion = str(data.get("motion_prompt") or "").strip()
            if not ok(image):
                return fallback
            image = with_spec(enforce_explicit(strip_character_echo(image, spec), user_message))[:1800]
            if not ok(motion):
                motion = fallback["motion_prompt"]
            motion = motion[:1200]
            return {
                "image_prompt": image,
                "motion_prompt": motion,
                "image_prompts": [image],
                "video_prompts": [{"image_prompt": image, "motion_prompt": motion}],
                "source": "llm",
            }
        raw_v = data.get("video_prompts")
        if not isinstance(raw_v, list):
            # Tolerate single-object response or image_prompts array
            if data.get("image_prompt"):
                raw_v = [{"image_prompt": data.get("image_prompt"), "motion_prompt": data.get("motion_prompt") or ""}]
            elif isinstance(data.get("image_prompts"), list):
                raw_v = [{"image_prompt": p, "motion_prompt": ""} for p in data.get("image_prompts")]
            else:
                raw_v = []
        vprompts = []
        fb_v = fallback.get("video_prompts") or []
        for idx_i, item in enumerate(raw_v):
            if not isinstance(item, dict):
                continue
            img = str(item.get("image_prompt") or "").strip()
            mot = str(item.get("motion_prompt") or "").strip()
            if not ok(img):
                continue
            img = with_spec(enforce_explicit(strip_character_echo(img, spec), user_message))[:1800]
            if not ok(mot):
                mot = (fb_v[idx_i % len(fb_v)]["motion_prompt"] if fb_v else fallback["motion_prompt"])
            vprompts.append({"image_prompt": img, "motion_prompt": mot[:1200]})
        if not vprompts:
            return fallback
        vprompts = vprompts[:n]
        i = 0
        while len(vprompts) < n:
            vprompts.append(fb_v[i % len(fb_v)] if fb_v else {"image_prompt": fallback["image_prompt"], "motion_prompt": fallback["motion_prompt"]})
            i += 1
        return {
            "image_prompt": vprompts[0]["image_prompt"],
            "motion_prompt": vprompts[0]["motion_prompt"],
            "image_prompts": [x["image_prompt"] for x in vprompts],
            "video_prompts": vprompts,
            "source": "llm",
        }

    raw = data.get("image_prompts")
    if isinstance(raw, str):
        raw = [raw]
    prompts = [
        with_spec(enforce_explicit(strip_character_echo(str(p).strip(), spec), user_message))[:1800]
        for p in (raw or [])
        if ok(str(p).strip())
    ]
    if not prompts:
        return fallback
    prompts = prompts[:n]
    if n > 1 and len(prompts) < n:
        extra = fallback["image_prompts"] or [prompts[0]]
        i = 0
        while len(prompts) < n:
            candidate = extra[i % len(extra)]
            if candidate in prompts:
                candidate = f"{candidate}, angle {start_index + len(prompts) + 1}"[:1800]
            prompts.append(candidate)
            i += 1
    prompts = prompts[:n]
    return {"image_prompt": prompts[0], "motion_prompt": "", "image_prompts": prompts, "source": "llm"}


def iter_prompt_chunks(
    user_message: str,
    *,
    character: str,
    kind: str,
    count: int = 1,
    chunk_size: int = PROMPT_CHUNK_SIZE,
    tool_prompts: list[str] | None = None,
    history: list[dict] | None = None,
    home: Path | None = None,
    llm_call=None,
    retries: int = 2,
    retry_delay: float = 0.8,
    is_cancelled=None,
):
    """Yield (chunk_index, start_index, chunk_result) in bounded chunks to avoid LLM HTTP 524 timeouts."""
    n = max(1, min(MAX_BATCH_COUNT, int(count or 1)))
    step = max(1, min(PROMPT_CHUNK_SIZE, int(chunk_size or PROMPT_CHUNK_SIZE)))
    spec = character_spec(character, home)
    prior_summaries: list[str] = []
    tools = [str(p).strip() for p in (tool_prompts or []) if str(p).strip()]
    chunk_idx = 0
    for start in range(0, n, step):
        if callable(is_cancelled) and is_cancelled():
            break
        size = min(step, n - start)
        chunk_tools = tools[start : start + size] if len(tools) >= start + size else (tools if start == 0 else [])
        res = craft_prompts_chunk(
            user_message,
            character=character,
            kind=kind,
            count=size,
            start_index=start,
            total_count=n,
            chunk_index=chunk_idx,
            prior_summaries=prior_summaries if prior_summaries else None,
            tool_prompts=chunk_tools,
            history=history,
            home=home,
            llm_call=llm_call,
            retries=retries,
            retry_delay=retry_delay,
        )
        for p in (res.get("image_prompts") or []):
            summary = _summarize_prompt_scene(p, spec)
            if summary:
                prior_summaries.append(summary)
        if len(prior_summaries) > 24:
            prior_summaries = prior_summaries[-24:]
        yield chunk_idx, start, res
        chunk_idx += 1


def craft_prompts(
    user_message: str,
    *,
    character: str,
    kind: str,
    count: int = 1,
    tool_prompts: list[str] | None = None,
    history: list[dict] | None = None,
    home: Path | None = None,
    llm_call=None,
    chunk_size: int = PROMPT_CHUNK_SIZE,
    retries: int = 2,
    retry_delay: float = 0.0,
    is_cancelled=None,
) -> dict:
    """Return {"image_prompt", "motion_prompt", "image_prompts", "source"} with clean English prompts.

    Automatically splits batches larger than PROMPT_CHUNK_SIZE (6) into bounded sub-batches with retry & fallback.
    """
    tools = [str(p).strip() for p in (tool_prompts or []) if str(p).strip()]
    n = max(1, min(MAX_BATCH_COUNT, int(count or 1)))
    if kind != "video" and n == 1 and len(tools) > 1 and requests_multiple_images(user_message):
        n = min(MAX_BATCH_COUNT, len(tools))
    step = max(1, min(PROMPT_CHUNK_SIZE, int(chunk_size or PROMPT_CHUNK_SIZE)))
    if n <= step:
        return craft_prompts_chunk(
            user_message,
            character=character,
            kind=kind,
            count=n,
            start_index=0,
            total_count=n,
            chunk_index=0,
            tool_prompts=tools,
            history=history,
            home=home,
            llm_call=llm_call,
            retries=retries,
            retry_delay=retry_delay,
        )
    all_images: list[str] = []
    all_videos: list[dict] = []
    sources: set[str] = set()
    for _cidx, _start, chunk in iter_prompt_chunks(
        user_message,
        character=character,
        kind=kind,
        count=n,
        chunk_size=step,
        tool_prompts=tools,
        history=history,
        home=home,
        llm_call=llm_call,
        retries=retries,
        retry_delay=retry_delay,
        is_cancelled=is_cancelled,
    ):
        sources.add(str(chunk.get("source") or "fallback"))
        all_images.extend(chunk.get("image_prompts") or [])
        if kind == "video":
            all_videos.extend(chunk.get("video_prompts") or [])
    if not all_images:
        return fallback_prompts(user_message, character=character, kind=kind, count=n, home=home, tool_prompts=tools)
    source = "llm" if sources == {"llm"} else ("fallback" if sources == {"fallback"} else "mixed")
    out = {
        "image_prompt": all_images[0],
        "motion_prompt": all_videos[0]["motion_prompt"] if all_videos else "",
        "image_prompts": all_images[:n],
        "source": source,
    }
    if kind == "video":
        out["video_prompts"] = all_videos[:n]
    return out
