"""Desktop and mobile Playwright check for the Captain cockpit xterm PTY."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from hermes_swarm.bot_ui import AgentDirectory, make_server

ROOT = Path(__file__).resolve().parents[1]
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
    (skill / "SKILL.md").write_text("# Lane watch\nWatch the active lane.\n", encoding="utf-8")
    (captain_home / "CAPTAIN.md").write_text("# Captain\nLive cockpit context.\n", encoding="utf-8")
    work = tmp / "workspaces" / "demo"
    work.mkdir(parents=True)
    (work / "README.md").write_text("Demo app workspace\n", encoding="utf-8")
    (work / "index.html").write_text("<html><body>demo</body></html>\n", encoding="utf-8")
    credit = tmp / "workspaces" / "clearrate-ai"
    credit.mkdir(parents=True)
    (credit / "index.html").write_text("<html><body>clearrate</body></html>\n", encoding="utf-8")
    arcade = tmp / "workspaces" / "ztype-shooter"
    arcade.mkdir(parents=True)
    (arcade / "index.html").write_text("<html><body>ztype</body></html>\n", encoding="utf-8")
    for name in ("creditscore-ai", "taxshield-ai", "loan-calc", "retro-visual-tests", "retro-arcade-type"):
        extra = tmp / "workspaces" / name
        extra.mkdir(parents=True)
        (extra / "notes.txt").write_text(f"{name}\n", encoding="utf-8")
    swarm = tmp / "workspaces" / "swarm-game"
    captain_dir = swarm / ".captain"
    captain_dir.mkdir(parents=True)
    (swarm / "index.html").write_text("<html><body>swarm game</body></html>\n", encoding="utf-8")
    (captain_dir / "state.json").write_text(
        """{
  "title": "Swarm Game",
  "status": "running",
  "summary": "Building gameplay and QA in parallel",
  "progress": {"done": 2, "total": 3},
  "needs_you": [{"id": "approve-art", "prompt": "Approve the hero sprite?", "options": ["Yes", "Revise"]}],
  "lanes": [
    {"id": "lane-gameplay", "name": "lane-gameplay", "role": "gameplay", "status": "running", "current_task": "Implement jump physics", "progress_pct": 62, "tmux_session": "lane-gameplay"},
    {"id": "lane-qa", "name": "lane-qa", "role": "qa", "status": "running", "current_task": "Playtest level 1", "progress_pct": 40, "tmux_session": "lane-qa"}
  ],
  "tasks": [
    {"id": "t1", "title": "Scaffold canvas", "status": "done", "lane": "lane-gameplay"},
    {"id": "t2", "title": "Jump physics", "status": "running", "lane": "lane-gameplay"},
    {"id": "t3", "title": "QA pass", "status": "idle", "lane": "lane-qa"}
  ],
  "cost_usd": 0.42
}
""",
        encoding="utf-8",
    )
    os.environ["HERDZ_CAPTAIN_PTY_LOCAL"] = "1"
    os.environ["HERDZ_CAPTAIN_PTY_SHELL"] = "/bin/bash" if Path("/bin/bash").is_file() else "/bin/sh"
    os.environ["HERDZ_CAPTAIN_HOME"] = str(captain_home)
    os.environ["HERDZ_CAPTAIN_WORKSPACES"] = str(tmp / "workspaces")
    os.environ["HERDZ_CAPTAIN_WORKSPACE_ROOT"] = str(tmp / "workspaces")
    os.environ["HERMES_SWARM_ROOT"] = str(ROOT)
    return home


def _assert_no_horizontal_scroll(page) -> None:
    metrics = page.evaluate("() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })")
    assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics


def _assert_captain_layout(page, desktop: bool) -> dict:
    layout = page.evaluate(
        """() => {
          const captains = document.getElementById('captains');
          const term = document.getElementById('cockpit-xterm');
          const info = document.getElementById('info-panel');
          const topbar = document.getElementById('captain-topbar');
          const bars = document.querySelectorAll('.captain-head, .cockpit-bar, .captain-tabs');
          const host = term ? term.getBoundingClientRect() : { width: 0, height: 0 };
          const canvas = term && term.querySelector('canvas');
          const screen = term && term.querySelector('.xterm-screen');
          return {
            topbars: document.querySelectorAll('#captain-topbar').length,
            cockpitBars: document.querySelectorAll('.cockpit-bar').length,
            duplicateRunning: [...document.querySelectorAll('strong, p, span')].filter((el) => (el.textContent || '').trim() === 'Captain · Running' || (el.textContent || '').trim() === 'Captain · Stopped').length,
            infoHidden: !info || info.hidden,
            termWidth: host.width,
            termHeight: host.height,
            captainsWidth: captains ? captains.getBoundingClientRect().width : 0,
            canvasW: canvas ? canvas.width : (screen ? screen.clientWidth : 0),
            canvasH: canvas ? canvas.height : (screen ? screen.clientHeight : 0),
            termText: term ? (term.innerText || '') : '',
            headCount: bars.length,
            topbarHeight: topbar ? topbar.getBoundingClientRect().height : 0,
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
          };
        }"""
    )
    assert layout["topbars"] == 1, layout
    assert layout["cockpitBars"] == 0, layout
    assert layout["infoHidden"] is True, layout
    assert layout["termHeight"] >= 160, layout
    assert layout["canvasW"] > 0 and layout["canvasH"] > 0, layout
    if desktop:
        mission = page.locator("#mission-panel")
        assert mission.count() == 1
        assert page.locator(".captain-mosaic").count() >= 1
        assert page.locator(".mc-bar").count() >= 1
        assert page.locator(".needs-banner").count() == 1
        assert page.locator("#captain-more").count() == 0
        assert page.locator('[data-captain-tab="mission"]').count() >= 1
        assert page.locator('[data-captain-layout="grid4"]').count() == 1
        assert page.locator("[data-folder-toggle='CredityUp Suite']").count() == 1
        assert page.locator("[data-folder-toggle='Arcade Games']").count() == 1
        assert page.locator("[data-preview-open]").count() >= 1
        assert page.locator("#project-tabs .project-tab").count() >= 1
        tabs = page.locator(".captain-tabs > .captain-tab")
        assert tabs.count() == 8
    _assert_no_horizontal_scroll(page)
    return layout


def _open_cockpit(page, port: int) -> None:
    page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    page.fill('input[name="username"]', "diogo")
    page.fill('input[name="password"]', "ui-pass")
    page.click('#login-form button[type="submit"]')
    page.wait_for_selector("#login", state="hidden", timeout=10000)
    if page.viewport_size and page.viewport_size["width"] <= 960:
        page.click("#open-sidebar")
        page.wait_for_selector("#sidebar.is-open", timeout=5000)
    page.click("#open-captains")
    page.wait_for_selector("#captain-cockpit .cockpit", timeout=10000)
    page.evaluate("() => document.getElementById('sidebar')?.classList.remove('is-open')")
    page.wait_for_selector("#cockpit-xterm .xterm", timeout=10000)
    page.locator("#cockpit-xterm").scroll_into_view_if_needed()
    page.wait_for_function(
        """() => {
          const host = document.getElementById('cockpit-xterm');
          const canvas = host && host.querySelector('canvas');
          const screen = host && host.querySelector('.xterm-screen');
          const painted = (canvas && canvas.width > 20 && canvas.height > 20) || (screen && screen.clientWidth > 20 && screen.clientHeight > 20);
          const text = host ? (host.innerText || '') : '';
          const pill = document.getElementById('cockpit-latency-pill');
          const live = pill && /\\d+\\s*ms/.test(pill.textContent || '');
          return Boolean(painted && text.trim().length > 0 && live);
        }""",
        timeout=15000,
    )


def _exercise(page) -> dict:
    page.locator("#cockpit-xterm").scroll_into_view_if_needed()
    helper = page.locator("#cockpit-xterm .xterm-helper-textarea")
    helper.focus()
    helper.type("echo HERDZ_XTERM_OK")
    helper.press("Enter")
    page.wait_for_function(
        """() => {
          const host = document.getElementById('cockpit-xterm');
          const text = host ? host.innerText : '';
          return text.includes('HERDZ_XTERM_OK');
        }""",
        timeout=8000,
    )
    page.click('[data-captain-tab="skills"]')
    page.wait_for_selector('[data-captain-skill-send="lane-watch"]', timeout=5000)
    page.click('[data-captain-skill-send="lane-watch"]')
    page.click('[data-captain-tab="memories"]')
    page.wait_for_selector('[data-captain-memory="CAPTAIN.md"]', timeout=5000)
    page.click('[data-captain-memory="CAPTAIN.md"]')
    page.locator(".cockpit-memory", has_text="CAPTAIN.md").locator("[data-captain-memory-send]").click()
    page.click('[data-captain-tab="mission"]')
    page.click('[data-captain-layout="split"]')
    page.wait_for_selector("#cockpit-xterm .xterm", timeout=5000)
    page.locator("#cockpit-xterm").scroll_into_view_if_needed()
    page.wait_for_function(
        """() => {
          const text = (document.getElementById('cockpit-xterm') || {}).innerText || '';
          return text.includes('CAPTAIN.md') || text.includes('HERDZ_XTERM_OK');
        }""",
        timeout=8000,
    )
    latency = page.locator("#cockpit-latency-pill").inner_text()
    session = page.locator("#cockpit-session-pill").inner_text()
    _assert_no_horizontal_scroll(page)
    return {"latency": latency, "session": session}


def main() -> None:
    tmp = Path("/tmp/herdz-pty-playwright")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    home = _seed(tmp)
    import hermes_swarm.captain as captain

    captain.subprocess.run = _runner  # type: ignore[method-assign]
    directory = AgentDirectory(tmp / "agents.json", tmp / "sessions.json", hermes_home=home)
    server = make_server("127.0.0.1", 0, directory, "ui-pass", b"session-secret", "http://127.0.0.1:9", "", hermes_home=home)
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
            _open_cockpit(desktop, port)
            results["desktop_layout"] = _assert_captain_layout(desktop, True)
            desktop.locator("#cockpit-spaces").evaluate("el => { el.scrollTop = 40; }")
            desktop.wait_for_timeout(1200)
            rail_scroll = desktop.locator("#cockpit-spaces").evaluate("el => el.scrollTop")
            assert rail_scroll >= 20, rail_scroll
            results["rail_scroll"] = rail_scroll
            results["desktop"] = _exercise(desktop)
            desktop.screenshot(path=str(ARTIFACTS / "after-captain-desktop-1280x800.png"), full_page=False)
            desktop.screenshot(path=str(ARTIFACTS / "captain-cockpit-xterm-desktop.png"), full_page=False)
            desktop.screenshot(path=str(ARTIFACTS / "after-captain-mission-desktop.png"), full_page=False)
            desktop.click('[data-captain-tab="skills"]')
            desktop.wait_for_selector("#captain-skills", timeout=5000)
            desktop.screenshot(path=str(ARTIFACTS / "after-captain-skills-desktop.png"), full_page=False)
            desktop.click('[data-captain-tab="costs"]')
            desktop.wait_for_selector("#costs-export", timeout=5000)
            desktop.click('[data-captain-tab="mission"]')
            desktop.click('[data-captain-layout="split"]')
            desktop.wait_for_selector("#cockpit-xterm .xterm", timeout=5000)
            desktop.click('[data-captain-layout="full"]')
            desktop.screenshot(path=str(ARTIFACTS / "after-captain-desktop-focus.png"), full_page=False)
            desktop.click('[data-captain-layout="split"]')
            mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            mobile.on("pageerror", lambda err: errors.append(str(err)))
            _open_cockpit(mobile, port)
            mobile.wait_for_selector(".cockpit-touch-keys", state="visible", timeout=5000)
            results["mobile_layout"] = _assert_captain_layout(mobile, False)
            mobile.locator("#mission-panel").scroll_into_view_if_needed()
            mobile.wait_for_selector(".needs-banner", timeout=5000)
            mobile.screenshot(path=str(ARTIFACTS / "after-captain-mission-mobile.png"), full_page=False)
            results["mobile"] = _exercise(mobile)
            results["page_errors"] = errors
            assert errors == [], errors
            mobile.locator('[data-pty-key="esc"]').scroll_into_view_if_needed()
            mobile.click('[data-pty-key="esc"]')
            mobile.click("#captain-controls-toggle")
            mobile.wait_for_function("() => getComputedStyle(document.getElementById('captain-pause')).display !== 'none'", timeout=3000)
            mobile.locator("#captain-pause").scroll_into_view_if_needed()
            mobile.screenshot(path=str(ARTIFACTS / "captain-cockpit-xterm-mobile-control.png"), full_page=False)
            mobile.locator(".cockpit-touch-keys").scroll_into_view_if_needed()
            mobile.screenshot(path=str(ARTIFACTS / "captain-cockpit-xterm-mobile.png"), full_page=False)
            browser.close()
    finally:
        server.shutdown()
    (ARTIFACTS / "captain-pty-playwright.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
