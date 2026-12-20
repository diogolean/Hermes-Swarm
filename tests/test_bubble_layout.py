"""User bubbles stay wide enough to wrap by sentence, not by word."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_user_bubble_css_does_not_shrink_to_the_placeholder():
    css = (ROOT / "web/swarm-bot/app.css").read_text(encoding="utf-8")
    script = (ROOT / "web/swarm-bot/app.js").read_text(encoding="utf-8")
    worker = (ROOT / "web/swarm-bot/sw.js").read_text(encoding="utf-8")
    assert 'const CACHE = "swarm-bot-71"' in worker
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
    page = (ROOT / "web/swarm-bot/index.html").read_text(encoding="utf-8")
    assert "access-menu" in page
    assert 'class="input-chips"' in page
    assert 'class="input-actions"' in page
    chips = page.split('class="input-chips"', 1)[1].split('class="input-actions"', 1)[0]
    actions = page.split('class="input-actions"', 1)[1].split("</form>", 1)[0]
    assert 'id="send"' not in chips
    assert 'id="send"' in actions
    assert 'id="mic"' in actions
    assert 'id="chat-stop"' in actions
    assert ".input-actions" in css
    assert "flex: 0 0 auto" in css.split(".input-actions", 1)[1].split("}", 1)[0]
    assert "composer-more" not in page
    assert "Supervised" in page
    assert "access-short" not in page
    assert 'id="swarm-arm"' in chips and 'id="council-arm"' in chips and 'id="qa-arm"' in chips
    assert "@media (max-width: 640px)" in css
    narrow = css.split("@media (max-width: 640px)", 1)[1]
    assert "overflow-x: auto" not in narrow
    assert "text-overflow: ellipsis" not in css.split(".input-chips .qa-arm", 1)[-1]
    assert ">Supervised<" in page
    assert ">QA Judge<" in page
    assert ">Compact<" in page
    assert ">Council<" in page
    assert ">Swarm<" in page
    assert 'class="access-short">Ask' not in page
    assert 'class="chip-short">QA' not in page
    assert "--chrome-scale" in css
    assert "function fitChrome()" in script
    assert "chipsBox.scrollWidth" in script
    assert "boxContains(chip, chipsBox)" in script
    assert "width <= 390" not in script
    assert 'setQaChipShort(true)' in script
    assert 'button.textContent = short ? "QA" : full' in script
    assert "#composer.is-busy .send { display: none; }" in narrow
    assert "safe-area-inset-bottom" in css
    assert "safe-area-inset-left" in css
    assert ".send-status.is-error #send-status-text" in css
    assert "Full access — never asks" in (ROOT / "web/swarm-bot/index.html").read_text(encoding="utf-8")
    assert "is-pending" in script
    assert "transcript-loading" in script.split("function syncChatTurnWidths", 1)[1].split("function ", 1)[0]
    assert "max-width: 560px" in css
    assert "gen-grid" in css
    assert "loading=\"lazy\"" in script
    assert "openLightbox" in script
    assert "gen-download-all" in script
    assert "Download all (.zip)" in script
