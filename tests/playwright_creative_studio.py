"""Desktop and mobile Playwright check for Creative Studio."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from PIL import Image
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


def _open_studio(page) -> None:
    if page.viewport_size and page.viewport_size["width"] <= 960:
        page.click("#open-sidebar")
        page.wait_for_selector("#sidebar.is-open", timeout=5000)
    page.click("#open-tools")
    page.wait_for_selector("#creative-studio:not([hidden])", timeout=10000)
    page.evaluate("() => document.getElementById('sidebar')?.classList.remove('is-open')")
    page.wait_for_timeout(250)


def _metrics(page) -> dict:
    return page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          innerWidth: window.innerWidth,
          title: (document.querySelector('#creative-studio h3') || {}).textContent || '',
          gpu: (document.querySelector('.cloud-gpu-label') || {}).textContent || '',
          gpuShown: (() => { const el = document.querySelector('.cloud-gpu-label'); return el ? getComputedStyle(el).display !== 'none' : false; })(),
          thumbs: document.querySelectorAll('#studio-grid img').length,
        })"""
    )


def main() -> None:
    tmp = Path("/tmp/herdz-creative-studio")
    if tmp.exists():
        import shutil

        shutil.rmtree(tmp)
    tmp.mkdir()
    home = tmp / "hermes"
    media = home / "media" / "runpod"
    media.mkdir(parents=True)
    Image.new("RGB", (160, 120), (30, 90, 160)).save(media / "hero.png")
    (home / "profiles").mkdir(parents=True)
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
            _open_studio(desktop)
            desktop.wait_for_selector("#studio-grid img", timeout=5000)
            metrics = _metrics(desktop)
            assert metrics["title"] == "Creative Studio", metrics
            assert metrics["gpu"] == "CLOUD GPU OFF", metrics
            assert metrics["gpuShown"] is True, metrics
            assert metrics["thumbs"] >= 1, metrics
            assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics
            desktop.click("#studio-grid button")
            desktop.wait_for_timeout(400)
            desktop.screenshot(path=str(ARTIFACTS / "creative_studio_desktop.png"), full_page=False)
            mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            mobile.on("pageerror", lambda err: errors.append(str(err)))
            mobile.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" and "401" not in msg.text else None)
            _login(mobile, port)
            _open_studio(mobile)
            mobile.wait_for_selector("#studio-grid img", timeout=5000)
            mobile_metrics = _metrics(mobile)
            assert mobile_metrics["title"] == "Creative Studio", mobile_metrics
            assert mobile_metrics["gpu"] == "CLOUD GPU OFF", mobile_metrics
            assert mobile_metrics["gpuShown"] is True, mobile_metrics
            assert mobile_metrics["scrollWidth"] <= mobile_metrics["innerWidth"], mobile_metrics
            mobile.screenshot(path=str(ARTIFACTS / "creative_studio_mobile.png"), full_page=False)
            results = {"errors": errors, "desktop": metrics, "mobile": mobile_metrics}
            assert errors == [], errors
            browser.close()
    finally:
        server.shutdown()
    (ARTIFACTS / "creative_studio_playwright.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
