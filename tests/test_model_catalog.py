import json
import threading
import urllib.request
from pathlib import Path

from hermes_swarm.bot_agents import FLASH_MODEL, PRO_MODEL, parse_model_command
from hermes_swarm.model_catalog import HYDROGEN_MODEL
from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.model_catalog import (
    CatalogError,
    HTTP_USER_AGENT,
    catalog_view,
    complete_direct,
    label_for,
    provider_chat_models,
    provider_for,
    read_provider_key,
    save_favorites,
    save_provider_key,
    _headers,
)


class _Body:
    def __init__(self, payload: dict):
        self.payload = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self.payload

    def __enter__(self) -> "_Body":
        return self

    def __exit__(self, *args) -> bool:
        return False


def test_labels_name_the_provider_and_commands_keep_deepseek_shortcuts(tmp_path: Path):
    assert label_for("deepseek-flash") == "DeepSeek V4 Flash"
    assert label_for("deepseek-v4-pro") == "DeepSeek V4 Pro"
    assert label_for("gemini-2.5-flash-lite") == "Gemini 2.5 Flash-Lite"
    assert label_for("gemini-4-hydrogen") == "Gemini 4 Hydrogen · Google"
    assert parse_model_command("/flash") == FLASH_MODEL
    assert parse_model_command("/v4") == PRO_MODEL
    assert parse_model_command("/hydrogen") == HYDROGEN_MODEL
    assert parse_model_command("/modelo deepseek-v4-pro") == PRO_MODEL
    assert parse_model_command("/modelo gemini-2.5-flash") == "gemini-2.5-flash"
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    reply = directory.command("/modelo deepseek-v4-pro", "panel:ui-reverse", True)
    assert "DeepSeek V4 Pro" in reply
    assert directory.active_model("panel:ui-reverse") == PRO_MODEL
    directory.command("/flash", "panel:ui-reverse", True)
    assert directory.active_model("panel:ui-reverse") == FLASH_MODEL


def test_list_failure_keeps_known_gemini_models(tmp_path: Path, monkeypatch):
    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DEEPINFRA_API_KEY", "TOGETHER_API_KEY", "FAL_KEY", "OPENROUTER_API_KEY", "OPEN_ROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    save_provider_key(tmp_path, "gemini", "gemini-secret-value")

    def opener(request, timeout=20):
        del request, timeout
        raise OSError("gemini-secret-value timeout")

    view = catalog_view(tmp_path, opener=opener)
    dumped = json.dumps(view)
    assert "gemini-secret-value" not in dumped
    gemini = next(item for item in view["providers"] if item["id"] == "gemini")
    assert gemini["connected"] is True
    assert "listing" in gemini["status"]
    ids = {item["id"] for item in gemini["models"]}
    assert HYDROGEN_MODEL in ids
    assert view["list_errors"]["gemini"]


def test_saving_a_provider_key_invalidates_cache(tmp_path: Path, monkeypatch):
    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DEEPINFRA_API_KEY", "TOGETHER_API_KEY", "FAL_KEY", "OPENROUTER_API_KEY", "OPEN_ROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    save_provider_key(tmp_path, "openai", "openai-cache-key-value")

    calls = {"count": 0}

    def opener(request, timeout=20):
        del timeout
        calls["count"] += 1
        return _Body({"data": [{"id": "gpt-4.1"}]})

    catalog_view(tmp_path, opener=opener)
    assert calls["count"] == 1
    catalog_view(tmp_path, opener=opener)
    assert calls["count"] == 1
    save_provider_key(tmp_path, "openai", "openai-cache-key-value-2")
    catalog_view(tmp_path, opener=opener)
    assert calls["count"] == 2


def test_openrouter_reads_the_alternate_env_name(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPEN_ROUTER_API_KEY", "sk-or-test-alias")
    assert read_provider_key(tmp_path, "openrouter") == "sk-or-test-alias"


def test_catalog_lists_connected_providers_and_hides_the_key(tmp_path: Path):
    phrase = "openai-test-key-value"
    save_provider_key(tmp_path, "openai", phrase)
    assert (tmp_path / "secrets" / "openai-api-key").stat().st_mode & 0o777 == 0o600

    def opener(request, timeout=20):
        if "api.openai.com" not in request.full_url:
            return _Body({"data": []})
        if request.get_header("Authorization") != f"Bearer {phrase}":
            raise CatalogError("auth header mismatch")
        return _Body({"data": [{"id": "gpt-4.1", "display_name": "OpenAI GPT-4.1"}]})

    view = catalog_view(tmp_path, opener=opener)
    dumped = json.dumps(view)
    assert phrase not in dumped
    openai = next(item for item in view["providers"] if item["id"] == "openai")
    assert openai["status"] == "connected"
    assert openai["models"][0]["id"] == "gpt-4.1"
    assert "GPT-4.1" in openai["models"][0]["label"]
    fal = next(item for item in view["providers"] if item["id"] == "fal")
    assert fal["kind"] == "media"
    assert fal["status"] == "not connected"
    assert fal["models"] == []


def test_a_model_name_keeps_the_provider(tmp_path: Path, monkeypatch):
    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DEEPINFRA_API_KEY", "TOGETHER_API_KEY", "FAL_KEY", "OPENROUTER_API_KEY", "OPEN_ROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    save_provider_key(tmp_path, "gemini", "gemini-test-key")

    def opener(request, timeout=20):
        del request, timeout
        return _Body(
            {
                "models": [
                    {
                        "name": "models/gemma-4-26b",
                        "displayName": "Gemma 4",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            }
        )

    view = catalog_view(tmp_path, opener=opener)
    row = next(item for item in view["models"] if item["id"] == "gemma-4-26b")
    assert row["label"] == "Google Gemini Gemma 4"


def test_favorites_stay_between_three_and_six(tmp_path: Path):
    path = tmp_path / "model-favorites.json"
    try:
        save_favorites(path, ["deepseek-flash", "deepseek-v4-pro"])
    except CatalogError:
        pass
    else:
        raise AssertionError("two favorites should be refused")
    chosen = save_favorites(path, ["deepseek-flash", "deepseek-v4-pro", "gemini-2.5-flash-lite", "extra-model"])
    assert chosen[0] == "deepseek-flash"
    assert len(chosen) == 4


def test_direct_chat_uses_gemini_and_fal_is_not_chat():
    def opener(request, timeout=20):
        assert "generativelanguage.googleapis.com" in request.full_url
        assert "key=" not in request.full_url
        body = json.loads(request.data)
        assert body["contents"][-1]["parts"][1] == {
            "inlineData": {"mimeType": "image/png", "data": "iVBORw=="}
        }
        return _Body({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    reply = complete_direct(
        "gemini",
        "gemini-2.5-flash",
        [{"role": "user", "content": "oi"}],
        "gemini-test-key",
        opener=opener,
        images=[("tela.png", "image/png", b"\x89PNG")],
    )
    assert reply == "ok"
    try:
        complete_direct("fal", "fal-ai/flux/dev", [{"role": "user", "content": "oi"}], "fal-test-key", opener=opener)
    except CatalogError as exc:
        assert "image, video, and audio" in str(exc)
    else:
        raise AssertionError("fal should not chat")


def test_provider_key_endpoint_does_not_echo_the_value(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json")
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
    phrase = "together-test-key-value"
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/connections/provider-key",
        data=json.dumps({"provider": "together", "key": phrase}).encode(),
        method="POST",
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        body = response.read().decode()
    assert "chave guardada" in body
    assert phrase not in body
    stored = (home / "secrets" / "together-api-key").read_text(encoding="utf-8")
    assert stored.strip() == phrase
    favorites = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/models/favorites",
        data=json.dumps({"favorites": ["deepseek-flash", "deepseek-v4-pro", "gemini-2.5-flash"]}).encode(),
        method="POST",
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(favorites, timeout=5) as response:
        assert response.status == 200
    server.shutdown()


def test_provider_headers_include_user_agent():
    headers = _headers("bearer", "secret-value")
    assert headers["Authorization"] == "Bearer secret-value"
    assert headers["User-Agent"] == HTTP_USER_AGENT


def test_together_model_list_accepts_top_level_array(tmp_path: Path):
    captured: list[str] = []

    def opener(request: urllib.request.Request, timeout: float = 20):
        captured.append(request.get_header("User-agent") or request.get_header("User-Agent") or "")
        payload = json.dumps(
            [
                {"id": "org/cheap-chat", "type": "chat", "pricing": {"input": 0.2, "output": 0.4}},
                {"id": "org/image-gen", "type": "image"},
            ]
        ).encode()

        class _Response:
            def read(self) -> bytes:
                return payload

            def __enter__(self):
                return self

            def __exit__(self, *args) -> bool:
                return False

        return _Response()

    home = tmp_path / "home"
    home.mkdir()
    rows, error = provider_chat_models(home, "together", "together-secret", opener=opener, force=True)
    assert not error
    assert captured == [HTTP_USER_AGENT]
    assert [row["id"] for row in rows] == ["org/cheap-chat"]
    assert rows[0]["price_label"].endswith("via Together")


def test_a_gemini_id_is_not_sent_to_deepseek():
    assert provider_for("gemini-3.5-flash-lite", {"gemini-3.5-flash-lite": "deepseek"}) == "gemini"
    assert provider_for("models/gemini-3.8-flash") == "gemini"
    assert provider_for("deepseek-flash", {"deepseek-flash": "deepseek"}) == "deepseek"
