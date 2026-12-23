"""The screenshot study prices a zip before it calls a model, and it drops secrets."""

from __future__ import annotations

import json
import struct
import zipfile
from pathlib import Path

import pytest

from hermes_swarm.ui_reverse import (
    UiReverseError,
    describe_request_url,
    estimate_study,
    image_tokens,
    list_images,
    run_study,
)


def _png(width: int = 8, height: int = 8) -> bytes:
    # A minimal PNG is more than a header. The size reader only needs IHDR.
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", width, height) + b"\x00" * 16


class _Response:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False


def _opener(payload: dict):
    body = json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}).encode()

    def open_request(request, timeout=60):
        del timeout
        assert "x-goog-api-key" in request.headers
        assert request.full_url == describe_request_url("csecret")
        assert "csecret" not in request.full_url
        return _Response(body)

    return open_request


def test_images_follow_filename_order_and_reject_zip_escape(tmp_path: Path):
    (tmp_path / "teste-02-survey.png").write_bytes(_png())
    (tmp_path / "teste-01-cadastro.png").write_bytes(_png(400, 300))
    names = [job.name for job in list_images(tmp_path)]
    assert names == ["teste-01-cadastro.png", "teste-02-survey.png"]
    assert image_tokens(960, 540) == 6 * 258
    archive = tmp_path / "shots.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("../x.png", _png())
    with pytest.raises(UiReverseError, match="escapes"):
        list_images(archive)


def test_run_writes_json_and_hides_a_card(tmp_path: Path):
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "teste-01-cadastro.png").write_bytes(_png())
    (folder / "teste-02-survey.png").write_bytes(_png())
    card = "4111111111111111"
    calls = {"n": 0}

    def opener(request, timeout=60):
        del timeout
        calls["n"] += 1
        assert "csecret" not in request.full_url
        if calls["n"] == 3:
            assert request.full_url.endswith("/models/gemini-3.8-flash:generateContent")
        else:
            assert request.full_url.endswith("/models/gemini-3.5-flash-lite:generateContent")
        if calls["n"] == 1:
            payload = {
                "tela": "cadastro",
                "url_visivel": "https://example.test/register",
                "logado": False,
                "layout": "duas colunas",
                "componentes": ["formulario"],
                "textos_chave": ["Personal", "Business"],
                "acoes_possiveis": ["criar conta"],
                "dados_mostrados": ["trial"],
                "dores_ux": ["escolha antes do formulario"],
            }
        elif calls["n"] == 2:
            payload = {"textos_chave": [card], "tela": "pagamento"}
        else:
            payload = {"fluxo": "cadastro depois da conta"}
        return _Response(json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}).encode())

    seen = {}

    def reasoner(prompt: str) -> str:
        seen["prompt"] = prompt
        return "# BUILD\n\n## Inventario\n\nFATO: cadastro em teste-01-cadastro.png.\n\nPENDENCIA: playground.\n"

    result = run_study(
        folder,
        tmp_path / "out",
        gemini_key="csecret",
        deepseek_key="",
        logged_in_from="teste-02-survey.png",
        opener=opener,
        reasoner=reasoner,
        method_skill="# Reverse Engineering SaaS\n\nObserve before proposing.",
    )
    assert result["skipped"] == ["teste-02-survey.png"]
    assert calls["n"] == 3
    assert card not in seen["prompt"]
    assert "Observe before proposing." in seen["prompt"]
    build = Path(result["build"]).read_text(encoding="utf-8")
    assert card not in build
    assert "teste-01-cadastro.png" in build
    assert "Imagens lidas: 2" in build
    assert "gemini-3.5-flash-lite" in build
    assert "gemini-3.8-flash" in build
    assert "deepseek-v4-pro" in build
    assert "raciocínio high" in build
    first = json.loads((tmp_path / "out" / "screens" / "01-teste-01-cadastro.json").read_text(encoding="utf-8"))
    assert first["logado"] is False
    assert first["tela"] == "cadastro"
    second = json.loads((tmp_path / "out" / "screens" / "02-teste-02-survey.json").read_text(encoding="utf-8"))
    assert second == {"arquivo": "teste-02-survey.png", "ordem": 2, "pular": True, "motivo": "segredo visivel"}
    estimate = estimate_study(list_images(folder))
    assert estimate["vision_usd_free_tier"] == "0"
    assert estimate["vision_model"] == "gemini-3.5-flash-lite"
    assert estimate["review_model"] == "gemini-3.8-flash"
    assert estimate["review_usd_free_tier"] == "0"
    assert estimate["reason_model"] == "deepseek-v4-pro"
    assert estimate["reasoning_effort"] == "high"


def test_missing_gemini_key_does_not_call_the_network(tmp_path: Path):
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "a.png").write_bytes(_png())

    def opener(request, timeout=60):
        del request, timeout
        raise AssertionError("network")

    with pytest.raises(UiReverseError, match="GEMINI_API_KEY"):
        run_study(folder, tmp_path / "out", gemini_key="", deepseek_key="x", opener=opener)


def test_file_secret_reads_the_hermes_env_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("HERMES_SWARM_HOME", str(tmp_path))
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "hermes.env").write_text("DEEPSEEK_API_KEY=desk-value\n", encoding="utf-8")
    from hermes_swarm.cli import _file_secret

    assert _file_secret("DEEPSEEK_API_KEY") == "desk-value"


def test_hydrogen_writer_falls_back_to_deepseek_v4_pro(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import urllib.error
    from unittest.mock import patch

    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "a.png").write_bytes(_png())

    def opener(request, timeout=60):
        del timeout
        if "gemini-4-hydrogen" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 503, "unavailable", None, None)
        payload = {"tela": "home", "logado": False}
        return _Response(json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}).encode())

    def fake_deepseek(prompt, api_key, model, effort="high", transport=None):
        del prompt, api_key, effort, transport
        assert model == "deepseek-v4-pro"
        return "# BUILD\n", {
            "input_tokens": 2,
            "output_tokens": 3,
            "usd": "0.000001",
            "window": "off-peak",
            "from_api": True,
        }

    with patch("hermes_swarm.ui_reverse._deepseek_build", side_effect=fake_deepseek):
        result = run_study(
            folder,
            tmp_path / "out",
            gemini_key="csecret",
            deepseek_key="desk-key",
            opener=opener,
            reason_model="gemini-4-hydrogen",
        )
    assert result["reason_model"] == "deepseek-v4-pro"
    build = Path(result["build"]).read_text(encoding="utf-8")
    assert "deepseek-v4-pro" in build


def test_reasoning_effort_high_is_sent_and_none_disables_thinking():
    from hermes_swarm.inference.openai_chat import HttpResponse
    from hermes_swarm.ui_reverse import _deepseek_build, writer_controls

    assert writer_controls("none") == {"thinking": {"type": "disabled"}}
    assert writer_controls("high") == {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}
    seen: dict[str, object] = {}

    class Transport:
        def request(self, method, url, headers, body, timeout):
            del method, url, headers, timeout
            seen["body"] = json.loads(body)
            raw = json.dumps(
                {
                    "choices": [{"message": {"content": "# BUILD"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "prompt_cache_miss_tokens": 3},
                }
            ).encode()
            return HttpResponse(200, raw)

    text, usage = _deepseek_build("escreva", "desk-key", "deepseek-v4-pro", "high", transport=Transport())
    assert text == "# BUILD"
    assert seen["body"]["model"] == "deepseek-v4-pro"
    assert seen["body"]["reasoning_effort"] == "high"
    assert seen["body"]["thinking"] == {"type": "enabled"}
    assert "desk-key" not in json.dumps(seen["body"])
    assert usage["from_api"] is True
    assert usage["output_tokens"] == 4


def test_record_question_uses_the_saved_models(tmp_path: Path):
    from hermes_swarm.bot_agents import Agent
    from hermes_swarm.bot_ui import AgentDirectory, make_server
    from hermes_swarm.ui_reverse import asks_study_record, ledger_reply, save_last_ledger, study_config

    assert asks_study_record("liste os arquivos que recebeu e quais modelos usou")
    assert asks_study_record("quais modelos usou")
    assert not asks_study_record("quais telas o produto tem")
    assert study_config({"vision_model": "nope", "reasoning_effort": "max"})["vision_model"] == "gemini-3.5-flash-lite"
    assert study_config({"reasoning_effort": "max"})["reasoning_effort"] == "max"
    empty = ledger_reply(None, study_config(None))
    assert "gemini-3.5-flash-lite" in empty
    assert "gemini-3.8-flash" in empty
    assert "deepseek-v4-pro" in empty
    assert "Imagens lidas: 0" in empty

    home = tmp_path / "home"
    home.mkdir()
    save_last_ledger(
        home,
        {
            "files": ["cadastro.png", "lista.png"],
            "images_read": 2,
            "images_kept": 2,
            "images_skipped": [],
            "stages": [
                {
                    "stage": "descricao",
                    "model": "gemini-3.5-flash-lite",
                    "label": "Gemini 3.5 Flash-Lite",
                    "images": 2,
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "tokens_source": "api",
                    "usd_free": "0",
                    "usd_if_billed": "0.000053",
                    "note": "",
                },
                {
                    "stage": "revisao",
                    "model": "gemini-3.8-flash",
                    "label": "Gemini 3.8 Flash",
                    "images": 0,
                    "input_tokens": 5,
                    "output_tokens": 6,
                    "tokens_source": "api",
                    "usd_free": "0",
                    "usd_if_billed": "0.000026",
                    "note": "",
                },
                {
                    "stage": "texto",
                    "model": "deepseek-v4-pro",
                    "label": "DeepSeek V4 Pro",
                    "effort": "high",
                    "images": 0,
                    "input_tokens": 7,
                    "output_tokens": 8,
                    "tokens_source": "api",
                    "usd": "0.000100",
                    "window": "off-peak",
                    "note": "",
                },
            ],
        },
    )
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    directory.agents["ui-reverse"] = Agent(
        id="ui-reverse",
        name="UI Reverse",
        description="estudo",
        instructions="",
        avatar_seed="ui-reverse",
        topic_id="24",
    )
    server = make_server(
        "127.0.0.1",
        0,
        directory,
        "ui-pass",
        b"session-secret",
        "http://127.0.0.1:9",
        "panel-gateway-key",
        hermes_home=home,
    )
    import threading
    import urllib.request

    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    login = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(login, timeout=5) as response:
        cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/chat",
        data=json.dumps(
            {
                "agent": "ui-reverse",
                "session": "panel:ui-reverse",
                "message": "liste os arquivos que recebeu e quais modelos usou",
            }
        ).encode(),
        method="POST",
        headers={"Cookie": cookie, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = json.loads(response.read().decode())
    assert payload["model"] == "deepseek-flash"
    assert payload.get("served_model") == "ui-reverse study ledger"
    assert "Model for this turn:" in payload["reply"]
    assert "cadastro.png" in payload["reply"]
    assert "lista.png" in payload["reply"]
    assert "Imagens lidas: 2" in payload["reply"]
    assert "gemini-3.5-flash-lite" in payload["reply"]
    assert "gemini-3.8-flash" in payload["reply"]
    assert "deepseek-v4-pro" in payload["reply"]
    assert "raciocínio high" in payload["reply"]
    assert "panel-gateway-key" not in payload["reply"]
    server.shutdown()
