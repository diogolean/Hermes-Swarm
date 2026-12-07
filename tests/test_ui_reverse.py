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
        else:
            payload = {"textos_chave": [card], "tela": "pagamento"}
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
    )
    assert result["skipped"] == ["teste-02-survey.png"]
    assert card not in seen["prompt"]
    assert card not in Path(result["build"]).read_text(encoding="utf-8")
    first = json.loads((tmp_path / "out" / "screens" / "01-teste-01-cadastro.json").read_text(encoding="utf-8"))
    assert first["logado"] is False
    assert first["tela"] == "cadastro"
    second = json.loads((tmp_path / "out" / "screens" / "02-teste-02-survey.json").read_text(encoding="utf-8"))
    assert second == {"arquivo": "teste-02-survey.png", "ordem": 2, "pular": True, "motivo": "segredo visivel"}
    estimate = estimate_study(list_images(folder))
    assert estimate["vision_usd_free_tier"] == "0"
    assert estimate["vision_model"] == "gemini-3.5-flash-lite"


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
