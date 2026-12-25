"""Desktop and mobile Playwright check for the Paid Media Expert panel."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.paid_media import ensure_runtime, import_gam_csv, record_recommendation

ARTIFACTS = Path("/opt/cursor/artifacts")
ARTIFACTS.mkdir(parents=True, exist_ok=True)

CSV = """Date,Site,Revenue
2026-12-24,winup,120.00
2026-12-24,mooseymoo1,15.00
"""


def _login(page, port: int) -> None:
    page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    page.fill('input[name="username"]', "diogo")
    page.fill('input[name="password"]', "ui-pass")
    page.click('#login-form button[type="submit"]')
    page.wait_for_selector("#login", state="hidden", timeout=10000)


def _open_paid_media(page) -> None:
    if page.viewport_size and page.viewport_size["width"] <= 960:
        page.click("#open-sidebar")
        page.wait_for_selector("#sidebar.is-open", timeout=5000)
    page.click('.agent[data-id="paid-media-expert"]')
    page.wait_for_selector("#paid-media:not([hidden])", timeout=10000)
    page.evaluate("() => document.getElementById('sidebar')?.classList.remove('is-open')")
    page.wait_for_timeout(250)


def _metrics(page) -> dict:
    return page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          innerWidth: window.innerWidth,
          shadow: (document.getElementById('paid-media-shadow') || {}).textContent || '',
          gpu: (document.querySelector('.cloud-gpu-label') || {}).textContent || '',
          gpuShown: (() => { const el = document.querySelector('.cloud-gpu-label'); return el ? getComputedStyle(el).display !== 'none' : false; })(),
          kpis: document.querySelectorAll('#paid-media-kpis .paid-media-kpi').length,
          title: (document.querySelector('#paid-media h3') || {}).textContent || '',
        })"""
    )


def main() -> None:
    tmp = Path("/tmp/herdz-paid-media")
    if tmp.exists():
        import shutil

        shutil.rmtree(tmp)
    tmp.mkdir()
    home = tmp / "hermes"
    (home / "profiles").mkdir(parents=True)
    ensure_runtime(home)
    import_gam_csv(home, CSV)
    media = home / "media" / "runpod"
    media.mkdir(parents=True)
    (media / "hero.png").write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x00\x03\x00\x01\x00\x05\xfe\xd4\xef\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    insights = {
        "collected_at": "2026-12-25T12:00:00Z",
        "accounts": [{"id": "act_1640155101145073", "status": "missing_token", "currency": "USD"}],
        "campaigns": [{"id": "c-test-1", "name": "Isolated Test Campaign", "status": "PAUSED", "account_id": "act_1640155101145073"}],
        "insights": [{"spend": 20, "campaign_id": "c-test-1", "currency": "USD"}],
    }
    path = home / "swarm-bot" / "paid-media" / "insights-latest.json"
    path.write_text(json.dumps(insights, indent=2) + "\n", encoding="utf-8")
    from hermes_swarm.paid_media import update_scope

    update_scope(home, campaign_id="c-test-1", enabled=True)
    record_recommendation(
        home,
        action="pause",
        campaign_id="c-test-1",
        reasoning="CTR dropped on the isolated test campaign.",
        projected_impact="No live write while Shadow Mode is on.",
        payload={"method": "POST", "path": "c-test-1", "body": {"status": "PAUSED"}},
    )
    directory = AgentDirectory(tmp / "agents.json", tmp / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    time.sleep(0.2)
    results = {}
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path="/usr/bin/google-chrome", headless=True, args=["--no-sandbox", "--disable-gpu"])
            desktop = browser.new_page(viewport={"width": 1280, "height": 800})
            errors = []
            desktop.on("pageerror", lambda err: errors.append(str(err)))
            desktop.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" and "401" not in msg.text else None)
            _login(desktop, port)
            _open_paid_media(desktop)
            desktop.wait_for_selector("#paid-media-kpis .paid-media-kpi", timeout=5000)
            metrics = _metrics(desktop)
            assert metrics["shadow"] == "SHADOW MODE", metrics
            assert metrics["gpu"] == "CLOUD GPU OFF", metrics
            assert metrics["gpuShown"] is True, metrics
            assert metrics["kpis"] == 6, metrics
            assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics
            desktop.screenshot(path=str(ARTIFACTS / "paid_media_desktop.png"), full_page=False)
            desktop.click("#paid-media-config-toggle")
            desktop.wait_for_selector("#paid-media-drawer:not([hidden])", timeout=3000)
            desktop.locator("#paid-media-drawer").scroll_into_view_if_needed()
            desktop.screenshot(path=str(ARTIFACTS / "paid_media_guardrails_desktop.png"), full_page=False)
            desktop.click("#paid-media-creative-toggle")
            desktop.wait_for_selector("#paid-media-creative:not([hidden])", timeout=5000)
            desktop.wait_for_selector("#paid-media-library button", timeout=5000)
            desktop.evaluate("() => document.getElementById('paid-media-creative')?.scrollIntoView({block:'start'})")
            desktop.wait_for_selector("#creative-stage", timeout=3000)
            desktop.screenshot(path=str(ARTIFACTS / "paid_media_creative_desktop.png"), full_page=False)
            desktop.click("#paid-media-secrets")
            desktop.wait_for_selector("#secrets-vault", timeout=5000)
            desktop.wait_for_selector("#secrets-list .secrets-row", timeout=5000)
            desktop.screenshot(path=str(ARTIFACTS / "paid_media_secrets_desktop.png"), full_page=False)
            mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            mobile.on("pageerror", lambda err: errors.append(str(err)))
            mobile.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" and "401" not in msg.text else None)
            _login(mobile, port)
            _open_paid_media(mobile)
            mobile.wait_for_selector("#paid-media-kpis .paid-media-kpi", timeout=5000)
            mobile_metrics = _metrics(mobile)
            assert mobile_metrics["shadow"] == "SHADOW MODE", mobile_metrics
            assert mobile_metrics["gpu"] == "CLOUD GPU OFF", mobile_metrics
            assert mobile_metrics["gpuShown"] is True, mobile_metrics
            assert mobile_metrics["kpis"] == 6, mobile_metrics
            assert mobile_metrics["scrollWidth"] <= mobile_metrics["innerWidth"], mobile_metrics
            mobile.screenshot(path=str(ARTIFACTS / "paid_media_mobile.png"), full_page=False)
            mobile.click("#paid-media-creative-toggle")
            mobile.wait_for_selector("#paid-media-creative:not([hidden])", timeout=5000)
            mobile.evaluate("() => document.getElementById('paid-media-creative')?.scrollIntoView({block:'start'})")
            mobile_creative = mobile.evaluate("() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })")
            assert mobile_creative["scrollWidth"] <= mobile_creative["innerWidth"], mobile_creative
            mobile.screenshot(path=str(ARTIFACTS / "paid_media_creative_mobile.png"), full_page=False)
            mobile.click("#paid-media-secrets")
            mobile.wait_for_selector("#secrets-vault", timeout=5000)
            mobile.wait_for_selector("#secrets-list .secrets-row", timeout=5000)
            mobile_secrets = mobile.evaluate("() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth, vault: document.getElementById('secrets-vault') ? document.getElementById('secrets-vault').innerText : '' })")
            assert mobile_secrets["scrollWidth"] <= mobile_secrets["innerWidth"], mobile_secrets
            assert "Secrets Vault" in mobile_secrets["vault"]
            mobile.screenshot(path=str(ARTIFACTS / "paid_media_secrets_mobile.png"), full_page=False)
            results = {"errors": errors, "desktop": metrics, "mobile": mobile_metrics, "mobile_creative": mobile_creative, "mobile_secrets": mobile_secrets}
            assert errors == [], errors
            browser.close()
    finally:
        server.shutdown()
    (ARTIFACTS / "paid_media_playwright.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
