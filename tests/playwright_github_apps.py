"""Desktop and mobile Playwright check for the GitHub Apps / Connections card."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from hermes_swarm.bot_ui import AgentDirectory, make_server
from hermes_swarm.connections import Catalog

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = Path("/opt/cursor/artifacts")
ARTIFACTS.mkdir(parents=True, exist_ok=True)


def _assert_no_horizontal_scroll(page) -> None:
    metrics = page.evaluate("() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })")
    assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics


def _login(page, port: int) -> None:
    page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    page.fill('input[name="username"]', "diogo")
    page.fill('input[name="password"]', "ui-pass")
    page.click('#login-form button[type="submit"]')
    page.wait_for_selector("#login", state="hidden", timeout=10000)


def _open_connections(page) -> None:
    if page.viewport_size and page.viewport_size["width"] <= 960:
        page.click("#open-sidebar")
        page.wait_for_selector("#sidebar.is-open", timeout=5000)
    page.click("#open-connections")
    page.wait_for_selector('[data-connection="github"]', timeout=10000)


def _open_apps(page) -> None:
    if page.viewport_size and page.viewport_size["width"] <= 960:
        page.click("#open-sidebar")
        page.wait_for_selector("#sidebar.is-open", timeout=5000)
    page.click("#agents >> text=Diogo")
    page.wait_for_selector("#info-panel", timeout=5000)
    if page.locator("#info-panel").is_hidden():
        page.click("#info-toggle")
    page.click('[data-info="apps"]')
    page.wait_for_selector('.apps-card [data-connection="github"]', timeout=10000)


def main() -> None:
    tmp = Path("/tmp/herdz-github-apps")
    home = tmp / "hermes"
    if tmp.exists():
        import shutil

        shutil.rmtree(tmp)
    home.mkdir(parents=True)
    directory = AgentDirectory(tmp / "agents.json", tmp / "sessions.json", hermes_home=home)
    catalog = Catalog(tmp / "connections.json")
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", catalog, hermes_home=home)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    time.sleep(0.2)
    results = {}
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path="/usr/bin/google-chrome",
                headless=True,
                args=["--no-sandbox", "--disable-gpu"],
            )
            desktop = browser.new_page(viewport={"width": 1280, "height": 800})
            errors = []
            desktop.on("pageerror", lambda err: errors.append(str(err)))
            _login(desktop, port)
            desktop.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            _open_connections(desktop)
            desktop.locator('[data-connection="github"]').scroll_into_view_if_needed()
            assert desktop.locator('[data-connection="github"] .github-badge').inner_text() == "Disconnected"
            assert desktop.locator("[data-github-connect]").count() >= 1
            assert desktop.locator(".cloud-gpu-label").inner_text() == "CLOUD GPU OFF"
            _assert_no_horizontal_scroll(desktop)
            desktop.screenshot(path=str(ARTIFACTS / "github_apps_connections_desktop.png"), full_page=False)
            desktop.click("#agents >> text=Developer")
            desktop.wait_for_timeout(400)
            if desktop.locator("#info-panel").is_hidden():
                desktop.click("#info-toggle")
            desktop.click('[data-info="apps"]')
            desktop.wait_for_selector('.apps-card [data-connection="github"]', timeout=10000)
            desktop.locator('.apps-card [data-connection="github"]').scroll_into_view_if_needed()
            desktop.screenshot(path=str(ARTIFACTS / "github_apps_panel_desktop.png"), full_page=False)
            _assert_no_horizontal_scroll(desktop)
            mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            mobile.on("pageerror", lambda err: errors.append(str(err)))
            _login(mobile, port)
            mobile.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            _open_connections(mobile)
            if not mobile.locator("#info-panel").is_hidden():
                mobile.click("#info-close")
            mobile.locator('[data-connection="github"]').scroll_into_view_if_needed()
            assert mobile.locator('[data-connection="github"] .github-badge').inner_text() == "Disconnected"
            _assert_no_horizontal_scroll(mobile)
            mobile.screenshot(path=str(ARTIFACTS / "github_apps_connections_mobile.png"), full_page=False)
            mobile.click("#open-sidebar")
            mobile.wait_for_selector("#sidebar.is-open", timeout=5000)
            mobile.click("#agents >> text=Developer")
            mobile.wait_for_timeout(400)
            if mobile.locator("#info-panel").is_hidden():
                mobile.click("#info-toggle")
            mobile.click('[data-info="apps"]')
            mobile.wait_for_selector('.apps-card [data-connection="github"]', timeout=10000)
            mobile.locator('.apps-card h3', has_text="GitHub").scroll_into_view_if_needed()
            _assert_no_horizontal_scroll(mobile)
            mobile.screenshot(path=str(ARTIFACTS / "github_apps_panel_mobile.png"), full_page=False)
            results["page_errors"] = errors
            results["desktop_scroll"] = desktop.evaluate("() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })")
            results["mobile_scroll"] = mobile.evaluate("() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })")
            assert errors == [], errors
            browser.close()
    finally:
        server.shutdown()
    (ARTIFACTS / "github_apps_playwright.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
