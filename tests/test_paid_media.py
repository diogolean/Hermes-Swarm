"""Paid Media Expert: DRE 2.0, shadow mode, guardrails, and panel APIs."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.paid_media import (
    LIVE_APPROVAL_PHRASE,
    MetaClient,
    PaidMediaError,
    collect_cycle,
    dre_2_0,
    enforce_guardrails,
    import_gam_csv,
    list_creative_library,
    load_config,
    panel_snapshot,
    parse_gam_csv,
    parse_insight_row,
    resolve_creative,
    save_config,
    stage_creative_test,
)


CSV = """Date,Site,Channel,Revenue
2026-12-24,winup,paid-search,100.00
2026-12-24,mooseymoo1,organic,40.00
2026-12-24,other,9223964000,10.00
"""


class FakeResponse:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "profiles").mkdir()
    return home


def test_dre_2_0_math_and_zero_spend():
    row = dre_2_0(100.0, 50.0)
    assert row["net_revenue"] == pytest.approx(94.0)
    assert row["profit"] == pytest.approx(44.0)
    assert row["roi_pct"] == pytest.approx(88.0)
    assert row["diogo_share"] == pytest.approx(22.0)
    empty = dre_2_0(80.0, 0.0)
    assert empty["roi_pct"] == 0.0
    assert empty["net_revenue"] == pytest.approx(75.2)


def test_gam_csv_excludes_organic_mooseymoo1():
    parsed = parse_gam_csv(CSV)
    assert parsed["gam_gross"] == pytest.approx(100.0)
    assert parsed["organic_excluded_usd"] == pytest.approx(50.0)


def test_shadow_mode_blocks_meta_writes(tmp_path: Path):
    home = _home(tmp_path)
    calls = []

    def opener(request, timeout=30):
        calls.append(request.get_method())
        raise AssertionError("Meta write must not be sent in shadow mode")

    client = MetaClient(home, opener=opener)
    result = client.mutate(
        "POST",
        "123/adsets",
        token="secret-token-value",
        payload={"name": "Test", "status": "ACTIVE", "daily_budget": 20},
        reasoning="create paused",
        campaign_id="c1",
    )
    assert result["sent"] is False
    assert result["shadow_mode"] is True
    assert calls == []
    recs = (home / "swarm-bot" / "paid-media" / "shadow-recommendations.jsonl").read_text(encoding="utf-8")
    assert "secret-token-value" not in recs
    row = json.loads(recs.splitlines()[-1])
    assert row["comparison_status"] == "pending"
    assert row["meta_payload"]["body"]["status"] == "PAUSED"


def test_guardrails_paused_budget_and_delete():
    paused = enforce_guardrails(
        method="POST",
        path="act_1/campaigns",
        payload={"name": "X", "status": "ACTIVE", "daily_budget": 25},
    )
    assert paused["status"] == "PAUSED"
    with pytest.raises(PaidMediaError, match="exceeds cap"):
        enforce_guardrails(method="POST", path="123", payload={"daily_budget": 80}, current_budget=20)
    with pytest.raises(PaidMediaError, match="increase"):
        enforce_guardrails(method="POST", path="123", payload={"daily_budget_usd": 40}, current_budget=20)
    with pytest.raises(PaidMediaError, match="delete"):
        enforce_guardrails(method="DELETE", path="123", payload={})
    with pytest.raises(PaidMediaError, match="delete"):
        enforce_guardrails(method="POST", path="123", payload={"status": "DELETED"})


def test_leave_shadow_requires_explicit_approval(tmp_path: Path):
    home = _home(tmp_path)
    assert load_config(home)["shadow_mode"] is True
    with pytest.raises(PaidMediaError, match="explicit approval"):
        save_config(home, {"shadow_mode": False})
    saved = save_config(home, {"shadow_mode": False}, confirm_live=True, approval_phrase=LIVE_APPROVAL_PHRASE)
    assert saved["shadow_mode"] is False
    assert saved["paused_only_creation"] is True
    assert saved["delete_disabled"] is True


def test_insights_parsing_and_collect_alerts(tmp_path: Path, monkeypatch):
    home = _home(tmp_path)
    monkeypatch.setenv("META_ACCESS_TOKEN", "tok-live-not-for-response")
    parsed = parse_insight_row(
        {
            "spend": "12.5",
            "impressions": "1000",
            "clicks": "20",
            "ctr": "2.0",
            "cpc": "0.62",
            "cpm": "12.5",
            "campaign_id": "c1",
            "adset_id": "a1",
            "actions": [
                {"action_type": "CY_Offerwall_Paid", "value": "2"},
                {"action_type": "CY_Rewarded_Complete", "value": "5"},
            ],
            "action_values": [{"action_type": "Purchase", "value": "40"}],
        }
    )
    assert parsed["spend"] == pytest.approx(12.5)
    assert parsed["purchases"] == pytest.approx(2)
    assert parsed["subscribes"] == pytest.approx(5)
    assert parsed["purchase_value"] == pytest.approx(40)

    def opener(request, timeout=30):
        url = request.full_url
        if request.get_method() != "GET":
            raise AssertionError("collector must not write")
        if url.rstrip("/").endswith("insights") or "/insights?" in url:
            return FakeResponse(
                {
                    "data": [
                        {
                            "spend": "80",
                            "impressions": "0",
                            "clicks": "0",
                            "ctr": "0",
                            "campaign_id": "c1",
                            "adset_id": "a1",
                            "actions": [],
                            "action_values": [],
                        }
                    ]
                }
            )
        if "/campaigns" in url:
            return FakeResponse({"data": [{"id": "c1", "name": "Test Campaign", "status": "ACTIVE", "effective_status": "ACTIVE"}]})
        if "/adsets" in url or "/ads" in url:
            return FakeResponse({"data": []})
        return FakeResponse({"id": "act_1640155101145073", "name": "Main", "currency": "USD"})

    result = collect_cycle(home, opener=opener, notify=False)
    blob = json.dumps(result)
    assert "tok-live-not-for-response" not in blob
    kinds = {row["kind"] for row in result["alerts"]}
    assert "spend_spike" in kinds or "high_cpa" in kinds or "zero_delivery" in kinds
    recs = (home / "swarm-bot" / "paid-media" / "shadow-recommendations.jsonl").read_text(encoding="utf-8")
    assert recs.strip()
    assert "tok-live-not-for-response" not in recs


def test_gam_import_and_panel_snapshot(tmp_path: Path):
    home = _home(tmp_path)
    imported = import_gam_csv(home, CSV)
    assert imported["gam_gross"] == pytest.approx(100)
    snap = panel_snapshot(home)
    assert snap["shadow_mode"] is True
    assert snap["dre"]["net_revenue"] == pytest.approx(94.0)
    assert snap["dre"]["organic_excluded_usd"] == pytest.approx(50.0)
    assert snap["config"]["paused_only_creation"] is True
    assert "META_ACCESS_TOKEN" in snap["token_status"]
    assert snap["token_status"]["META_ACCESS_TOKEN"] in {True, False}


def test_paid_media_api_hides_tokens(tmp_path: Path, monkeypatch):
    home = _home(tmp_path)
    monkeypatch.setenv("META_ACCESS_TOKEN", "super-secret-meta-token")
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def call(path: str, payload: dict | None = None, cookie: str = "", method: str = "GET"):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/login",
            data=json.dumps({"username": "diogo", "password": "ui-pass"}).encode(),
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as response:
            cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
        status, body = call("/api/paid-media", cookie=cookie)
        assert status == 200
        assert "super-secret-meta-token" not in body
        payload = json.loads(body)
        assert payload["shadow_mode"] is True
        assert payload["config"]["delete_disabled"] is True
        status, body = call("/api/paid-media/gam/import", {"csv": CSV}, cookie, "POST")
        assert status == 200
        imported = json.loads(body)
        assert imported["dre"]["gam_gross"] == pytest.approx(100)
        assert "super-secret-meta-token" not in body
        status, body = call("/api/agents", cookie=cookie)
        ids = [row["id"] for row in json.loads(body)["agents"]]
        assert "paid-media-expert" in ids
        status, page = call("/")
        assert "Paid Media Expert" in page
        assert "SHADOW MODE" in page
        assert "CLOUD GPU OFF" in page
        assert "Creative Test Launcher" in page
    finally:
        server.shutdown()


def _png() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"x" * 40


def test_creative_library_blocks_path_traversal(tmp_path: Path):
    home = _home(tmp_path)
    media = home / "media" / "runpod"
    media.mkdir(parents=True)
    image = media / "hero.png"
    image.write_bytes(_png())
    listed = list_creative_library(home)
    assert listed["creatives"][0]["filename"] == "hero.png"
    assert listed["creatives"][0]["type"] == "image"
    resolve_creative(home, "runpod/hero.png")
    try:
        resolve_creative(home, "../secrets/vault.env")
        raise AssertionError("path traversal must fail")
    except PaidMediaError:
        pass
    try:
        resolve_creative(home, "/etc/passwd")
        raise AssertionError("absolute path must fail")
    except PaidMediaError:
        pass


def test_shadow_stage_creative_sends_no_meta_writes(tmp_path: Path):
    home = _home(tmp_path)
    media = home / "media" / "civitai"
    media.mkdir(parents=True)
    (media / "ad.png").write_bytes(_png())
    calls = []

    def opener(request, timeout=30):
        calls.append(request.get_method())
        raise AssertionError("shadow creative staging must not call Meta")

    result = stage_creative_test(
        home,
        {
            "media_path": "civitai/ad.png",
            "account_id": "act_1640155101145073",
            "adset_id": "adset-1",
            "page_id": "page-1",
            "name": "Shadow creative",
            "primary_text": "Try this",
            "headline": "Headline",
            "destination_url": "https://example.com",
            "call_to_action": "LEARN_MORE",
            "status": "ACTIVE",
        },
        opener=opener,
    )
    assert result["sent"] is False
    assert result["shadow_mode"] is True
    assert calls == []
    rec = result["recommendation"]
    assert rec["action"] == "stage_creative_test"
    assert rec["meta_payload"]["ad"]["body"]["status"] == "PAUSED"
    log = (home / "swarm-bot" / "paid-media" / "shadow-recommendations.jsonl").read_text(encoding="utf-8")
    assert "stage_creative_test" in log
    assert "PAUSED" in log

