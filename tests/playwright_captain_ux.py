"""Desktop and mobile Playwright check for Captain UX refinements."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from hermes_swarm.bot_ui import AgentDirectory, make_server

ARTIFACTS = Path("/opt/cursor/artifacts")
ARTIFACTS.mkdir(parents=True, exist_ok=True)


class Done:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _runner(argv, input=None, capture_output=True, text=True, timeout=20, check=False):
    del capture_output, text, timeout, check
    if argv[:2] == ["docker", "inspect"]:
        return Done("true\n", returncode=0)
    if "tmux" in argv and "ls" in argv:
        return Done("captain-main\nlane-demo\n")
    if "tmux" in argv and "capture-pane" in argv:
        return Done("ready\n")
    return Done(input or "")


def _seed(tmp: Path) -> Path:
    home = tmp / "hermes"
    home.mkdir()
    captain_home = tmp / "captain-home"
    skill = captain_home / ".agents" / "skills" / "lane-watch"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Lane watch\n", encoding="utf-8")
    (captain_home / "CAPTAIN.md").write_text("# Captain\n", encoding="utf-8")
    work = tmp / "workspaces" / "clearrate-ai"
    work.mkdir(parents=True)
    (work / "index.html").write_text("<html><body>clearrate</body></html>\n", encoding="utf-8")
    (work / ".captain").mkdir()
    (work / ".captain" / "state.json").write_text(
        json.dumps({"title": "ClearRate AI", "status": "ready", "summary": "Ready preview", "cost_usd": 0.42, "updated_at": "2026-12-25T12:00:00Z"}),
        encoding="utf-8",
    )
    swarm = tmp / "workspaces" / "swarm-game"
    (swarm / ".captain").mkdir(parents=True)
    (swarm / "index.html").write_text("<html><body>swarm</body></html>\n", encoding="utf-8")
    (swarm / ".captain" / "state.json").write_text(
        json.dumps({"title": "Swarm Game", "status": "running", "summary": "Building", "progress": {"done": 1, "total": 2}, "needs_you": [{"prompt": "Approve?"}], "lanes": [{"id": "lane-gameplay", "name": "lane-gameplay", "status": "running", "current_task": "Jump"}]}),
        encoding="utf-8",
    )
    os.environ["HERDZ_CAPTAIN_PTY_LOCAL"] = "1"
    os.environ["HERDZ_CAPTAIN_PTY_SHELL"] = "/bin/bash" if Path("/bin/bash").is_file() else "/bin/sh"
    os.environ["HERDZ_CAPTAIN_HOME"] = str(captain_home)
    os.environ["HERDZ_CAPTAIN_WORKSPACES"] = str(tmp / "workspaces")
    os.environ["HERDZ_CAPTAIN_WORKSPACE_ROOT"] = str(tmp / "workspaces")
    return home


def _login(page, port: int) -> None:
    page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    page.fill('input[name="username"]', "diogo")
    page.fill('input[name="password"]', "ui-pass")
    page.click('#login-form button[type="submit"]')
    page.wait_for_selector("#login", state="hidden", timeout=10000)


def _open_captain(page) -> None:
    if page.viewport_size and page.viewport_size["width"] <= 960:
        page.click("#open-sidebar")
        page.wait_for_selector("#sidebar.is-open", timeout=5000)
    page.click("#open-captains")
    page.wait_for_selector("#captain-cockpit .cockpit", timeout=10000)
    page.evaluate("() => document.getElementById('sidebar')?.classList.remove('is-open')")
    page.wait_for_timeout(200)


def _no_overflow(page) -> None:
    metrics = page.evaluate("() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })")
    assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics


def main() -> None:
    tmp = Path("/tmp/herdz-captain-ux")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir()
    home = _seed(tmp)
    import hermes_swarm.captain as captain

    captain.subprocess.run = _runner  # type: ignore[method-assign]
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
            _login(desktop, port)
            _open_captain(desktop)
            desktop.wait_for_selector('[data-captain-tab="mission"].is-active', timeout=5000)
            header = desktop.evaluate(
                """() => {
                  const pill = document.querySelector('.usage-pill');
                  const gpu = document.querySelector('.cloud-gpu-label');
                  return {
                    pill: pill ? getComputedStyle(pill).fontSize : '',
                    gpu: gpu ? gpu.textContent : '',
                    scale: getComputedStyle(document.documentElement).getPropertyValue('--chrome-scale').trim(),
                  };
                }"""
            )
            assert header["gpu"] == "CLOUD GPU OFF", header
            assert float(str(header["pill"]).replace("px", "") or 0) >= 11, header
            desktop.click('[data-captain-layout="full"]')
            desktop.screenshot(path=str(ARTIFACTS / "captain_ux_full_desktop.png"), full_page=False)
            desktop.click('[data-captain-layout="grid4"]')
            desktop.wait_for_selector("#captain-mosaic .mosaic-pane", timeout=5000)
            assert desktop.locator("#captain-mosaic .mosaic-pane").count() == 4
            desktop.screenshot(path=str(ARTIFACTS / "captain_ux_grid4_desktop.png"), full_page=False)
            desktop.click('[data-captain-layout="grid6"]')
            desktop.wait_for_function("() => document.querySelectorAll('#captain-mosaic .mosaic-pane').length === 6", timeout=5000)
            desktop.screenshot(path=str(ARTIFACTS / "captain_ux_grid6_desktop.png"), full_page=False)
            desktop.click("#captain-model")
            desktop.wait_for_selector("#model-menu:not([hidden])", timeout=5000)
            desktop.screenshot(path=str(ARTIFACTS / "captain_ux_model_modal_desktop.png"), full_page=False)
            desktop.keyboard.press("Escape")
            desktop.wait_for_function("() => document.getElementById('model-menu').hidden", timeout=3000)
            desktop.click('[data-captain-tab="results"]')
            desktop.wait_for_selector("#captain-results", timeout=5000)
            desktop.click('[data-results-scope="all"]')
            desktop.wait_for_timeout(400)
            desktop.screenshot(path=str(ARTIFACTS / "captain_ux_results_desktop.png"), full_page=False)
            desktop.click('[data-captain-tab="queue"]')
            desktop.wait_for_selector("#captain-queue", timeout=5000)
            assert "No active jobs queued" in desktop.locator("#captain-queue").inner_text() or "Active" in desktop.locator("#captain-queue").inner_text()
            desktop.screenshot(path=str(ARTIFACTS / "captain_ux_queue_desktop.png"), full_page=False)
            desktop.click('[data-captain-tab="inspector"]')
            desktop.wait_for_selector("#captain-orchestration", timeout=5000)
            desktop.screenshot(path=str(ARTIFACTS / "captain_ux_inspector_desktop.png"), full_page=False)
            _no_overflow(desktop)
            mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            mobile.on("pageerror", lambda err: errors.append(str(err)))
            _login(mobile, port)
            _open_captain(mobile)
            mobile.wait_for_selector("#cockpit-xterm", timeout=10000)
            mobile.wait_for_timeout(400)
            metrics = mobile.evaluate(
                """() => {
                  const chat = document.querySelector('.chat-bar');
                  const top = document.getElementById('captain-topbar');
                  const term = document.getElementById('cockpit-xterm');
                  const mission = document.getElementById('mission-panel');
                  const projects = document.getElementById('cockpit-spaces');
                  const gpu = document.querySelector('.cloud-gpu-label');
                  const chrome = (chat ? chat.getBoundingClientRect().height : 0) + (top ? top.getBoundingClientRect().height : 0);
                  const visible = (el) => {
                    if (!el) return 0;
                    const box = el.getBoundingClientRect();
                    return Math.max(0, Math.min(box.bottom, window.innerHeight) - Math.max(box.top, 0));
                  };
                  return {
                    chrome,
                    chatH: chat ? chat.getBoundingClientRect().height : 0,
                    topH: top ? top.getBoundingClientRect().height : 0,
                    termH: term ? term.getBoundingClientRect().height : 0,
                    termVisible: visible(term),
                    missionH: mission ? mission.getBoundingClientRect().height : 0,
                    missionVisible: visible(mission),
                    projectsH: projects ? projects.getBoundingClientRect().height : 0,
                    gpu: gpu ? gpu.textContent : '',
                    gpuShown: gpu ? getComputedStyle(gpu).display !== 'none' : false,
                    controlsHidden: getComputedStyle(document.getElementById('captain-pause')).display === 'none',
                    projectsBar: (projects && projects.textContent) || '',
                    scrollWidth: document.documentElement.scrollWidth,
                    innerWidth: window.innerWidth,
                  };
                }"""
            )
            assert metrics["gpu"] == "CLOUD GPU OFF", metrics
            assert metrics["gpuShown"] is True, metrics
            assert metrics["chrome"] < 180, metrics
            assert metrics["chatH"] <= 48, metrics
            assert metrics["topH"] <= 82, metrics
            row = mobile.evaluate(
                """() => {
                  const status = document.querySelector('.captain-status').getBoundingClientRect();
                  const model = document.getElementById('captain-model').getBoundingClientRect();
                  const toggle = document.getElementById('captain-controls-toggle').getBoundingClientRect();
                  return { statusTop: status.top, modelTop: model.top, toggleTop: toggle.top };
                }"""
            )
            assert abs(row["modelTop"] - row["statusTop"]) < 8, row
            assert abs(row["toggleTop"] - row["statusTop"]) < 8, row
            assert metrics["termH"] >= 240, metrics
            assert metrics["termVisible"] >= 180, metrics
            assert metrics["missionVisible"] >= 120, metrics
            assert metrics["projectsH"] <= 44, metrics
            assert metrics["controlsHidden"] is True, metrics
            assert "Projects" in metrics["projectsBar"], metrics
            assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics
            _no_overflow(mobile)
            mobile.screenshot(path=str(ARTIFACTS / "captain_ux_mobile.png"), full_page=False)
            mobile.screenshot(path=str(ARTIFACTS / "captain_mobile_compact.png"), full_page=False)
            mobile.click("#captain-controls-toggle")
            mobile.wait_for_function("() => getComputedStyle(document.getElementById('captain-pause')).display !== 'none'", timeout=3000)
            mobile.click("#captain-controls-toggle")
            desktop_layout = desktop.evaluate(
                """() => ({
                  full: getComputedStyle(document.querySelector('[data-captain-layout="full"]')).display,
                  grid4: getComputedStyle(document.querySelector('[data-captain-layout="grid4"]')).display,
                  toggle: getComputedStyle(document.getElementById('captain-controls-toggle')).display,
                  more: getComputedStyle(document.getElementById('captain-layout-more')).display,
                })"""
            )
            assert desktop_layout["full"] != "none", desktop_layout
            assert desktop_layout["grid4"] != "none", desktop_layout
            assert desktop_layout["toggle"] == "none", desktop_layout
            assert desktop_layout["more"] == "none", desktop_layout
            results["errors"] = errors
            results["header"] = header
            results["mobile"] = metrics
            results["desktop_layout"] = desktop_layout
            assert errors == [], errors
            browser.close()
    finally:
        server.shutdown()
    (ARTIFACTS / "captain_ux_playwright.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
