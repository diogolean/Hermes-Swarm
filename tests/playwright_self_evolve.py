"""Desktop and mobile Playwright check for Self-Evolution."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from hermes_swarm.bot_ui import AgentDirectory, make_server

ARTIFACTS = Path("/opt/cursor/artifacts")
ARTIFACTS.mkdir(parents=True, exist_ok=True)


def _login(page, port: int) -> None:
    page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    page.fill('input[name="username"]', "diogo")
    page.fill('input[name="password"]', "ui-pass")
    page.click('#login-form button[type="submit"]')
    page.wait_for_selector("#login", state="hidden", timeout=10000)


def _open_evolve(page) -> None:
    if page.viewport_size and page.viewport_size["width"] <= 960:
        page.click("#open-sidebar")
        page.wait_for_selector("#sidebar.is-open", timeout=5000)
    page.click("#open-evolve")
    page.wait_for_selector("#self-evolve:not([hidden])", timeout=10000)
    page.evaluate("() => document.getElementById('sidebar')?.classList.remove('is-open')")
    page.wait_for_timeout(250)


def _metrics(page) -> dict:
    return page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          innerWidth: window.innerWidth,
          banner: (document.querySelector('.evolve-banner') || {}).innerText || '',
          gpu: (document.querySelector('.cloud-gpu-label') || {}).textContent || '',
          gpuShown: (() => { const el = document.querySelector('.cloud-gpu-label'); return el ? getComputedStyle(el).display !== 'none' : false; })(),
          cards: document.querySelectorAll('.evolve-card').length,
          approveDisabled: (() => { const btn = document.querySelector('[data-evolve-approve]'); return btn ? btn.disabled : true; })(),
        })"""
    )


def main() -> None:
    tmp = Path("/tmp/herdz-self-evolve")
    if tmp.exists():
        import shutil

        shutil.rmtree(tmp)
    tmp.mkdir()
    home = tmp / "hermes"
    (home / "profiles").mkdir(parents=True)
    ledger = home / "swarm-bot" / "self-evolve"
    ledger.mkdir(parents=True)
    (ledger / "proposals.json").write_text(
        json.dumps(
            {
                "proposals": [
                    {
                        "id": "se-demo",
                        "title": "Safer Captain chrome",
                        "goal": "Keep production read-only and gate deploys.",
                        "branch": "self-evolve/safer-captain-chrome-120000",
                        "pr_url": "",
                        "status": "pr_ready",
                        "tests_passed": True,
                        "test_summary": {"pytest": "passed", "node_check": "passed", "invariants": "passed"},
                        "changed_files": ["web/swarm-bot/app.js"],
                    },
                    {
                        "id": "se-blocked",
                        "title": "Unverified change",
                        "goal": "Should stay blocked.",
                        "branch": "self-evolve/unverified-change-120001",
                        "status": "failed",
                        "tests_passed": False,
                        "test_summary": {"pytest": "failed", "node_check": "passed", "invariants": "passed"},
                        "changed_files": [],
                    },
                ]
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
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
            _open_evolve(desktop)
            desktop.wait_for_selector(".evolve-card", timeout=5000)
            metrics = _metrics(desktop)
            assert "Read-only production" in metrics["banner"], metrics
            assert metrics["gpu"] == "CLOUD GPU OFF", metrics
            assert metrics["gpuShown"] is True, metrics
            assert metrics["cards"] == 2, metrics
            assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics
            desktop.screenshot(path=str(ARTIFACTS / "self_evolve_desktop.png"), full_page=False)
            mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            mobile.on("pageerror", lambda err: errors.append(str(err)))
            mobile.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" and "401" not in msg.text else None)
            _login(mobile, port)
            _open_evolve(mobile)
            mobile.wait_for_selector(".evolve-card", timeout=5000)
            mobile_metrics = _metrics(mobile)
            assert mobile_metrics["gpu"] == "CLOUD GPU OFF", mobile_metrics
            assert mobile_metrics["gpuShown"] is True, mobile_metrics
            assert mobile_metrics["scrollWidth"] <= mobile_metrics["innerWidth"], mobile_metrics
            mobile.screenshot(path=str(ARTIFACTS / "self_evolve_mobile.png"), full_page=False)
            results = {"errors": errors, "desktop": metrics, "mobile": mobile_metrics}
            assert errors == [], errors
            browser.close()
    finally:
        server.shutdown()
    (ARTIFACTS / "self_evolve_playwright.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
