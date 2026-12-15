"""User bubbles stay wide enough to wrap by sentence, not by word."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_user_bubble_css_does_not_shrink_to_the_placeholder():
    css = (ROOT / "web/swarm-bot/app.css").read_text(encoding="utf-8")
    script = (ROOT / "web/swarm-bot/app.js").read_text(encoding="utf-8")
    worker = (ROOT / "web/swarm-bot/sw.js").read_text(encoding="utf-8")
    assert 'const CACHE = "swarm-bot-50"' in worker
    assert ".chat-turn .bubble.user" in css
    assert "width: max-content;" in css
    assert "max-width: min(80%, 36rem);" in css
    assert "min-width: min(100%, 12rem);" in css
    assert "word-break: normal;" in css
    tag = css.split(".intake-tag", 1)[1].split("}", 1)[0]
    assert "width: 0;" in tag
    assert "min-width: 100%;" in tag
    assert ".bubble.assistant.is-pending" in css
    assert ".send-status.is-stall .dots" in css
    assert "think-bars--bubble" in css
    assert "think-bars think-bars--bubble" in script
    assert "user.style.width = `${width}px`" not in script
    assert "Waiting for approval" in script
    intake = (ROOT / "web/swarm-bot/intake.js").read_text(encoding="utf-8")
    assert "Stopped — no progress for 10 min" in intake
    assert "finalRunStatus" in script
    assert "access-menu" in (ROOT / "web/swarm-bot/index.html").read_text(encoding="utf-8")
    assert "Full access — never asks" in (ROOT / "web/swarm-bot/index.html").read_text(encoding="utf-8")
    assert "is-pending" in script
    assert "transcript-loading" in script.split("function syncChatTurnWidths", 1)[1].split("function ", 1)[0]
