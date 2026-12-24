"""Conversation tabs stay in the chat pane and keep inactive tabs lightweight."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "web" / "swarm-bot" / "index.html").read_text(encoding="utf-8")
SCRIPT = (ROOT / "web" / "swarm-bot" / "app.js").read_text(encoding="utf-8")
STYLE = (ROOT / "web" / "swarm-bot" / "app.css").read_text(encoding="utf-8")


def test_tab_strip_lives_in_the_chat_pane():
    assert 'id="conv-tabs"' in PAGE
    assert 'role="tablist"' in PAGE
    assert 'aria-label="Conversation tabs"' in PAGE
    assert 'id="sidebar-scrim"' in PAGE
    chat = PAGE.split('<main class="chat">', 1)[1]
    assert 'id="conv-tabs"' in chat
    assert 'id="conv-tabs"' not in PAGE.split('<main class="chat">', 1)[0]


def test_mobile_tabs_do_not_outrank_the_agents_drawer():
    assert "z-index: 30" in STYLE
    assert ".sidebar-scrim" in STYLE
    assert "overflow-x: auto" in STYLE
    assert ".conv-tabs" in STYLE
    assert "isolation: isolate" in STYLE
    assert "CLOUD GPU ON" not in STYLE


def test_chrome_tab_memory_helpers_are_present():
    for needle in (
        "function unmountTranscriptDom(",
        "function closeConversationTab(",
        "function activateConversationTab(",
        "function evictTabCache(",
        "TAB_CACHE_LIMIT = 6",
        "TAB_MESSAGE_LIMIT = 40",
        "tab.draft",
        "tab.scroll",
    ):
        assert needle in SCRIPT
    assert "replaceChildren()" in SCRIPT
