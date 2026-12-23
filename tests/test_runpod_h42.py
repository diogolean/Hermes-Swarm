"""RunPod connections, LoRAs, workflows, and idle stop. No live network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_swarm.link_store import (
    LinkError,
    granted_api,
    granted_api_named,
    granted_ssh,
    public_store,
    save_api,
    save_ssh,
    set_grant,
    store_path,
)
from hermes_swarm.lora_registry import load_loras, sync_lora, sync_pending
from hermes_swarm.media_library import resolve_media
from hermes_swarm.bot_ui import AgentDirectory

try:
    from hermes_swarm.bot_ui import load_agent_activity, mark_agent_talked
except ImportError:  # this swarm branch does not ship the live activity helpers
    load_agent_activity = None
    mark_agent_talked = None
from hermes_swarm.runpod_gen import (
    REST,
    RunPodError,
    generate_images,
    idle_watch,
    image_workflow,
    pod_status,
    resolve_ssh,
    ssh_exec,
    start_pod,
    stop_pod,
    touch_activity,
    video_workflow,
)


class _Body:
    def __init__(self, payload, status=200):
        self._payload = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _home(tmp_path: Path) -> Path:
    save_api(tmp_path, ident="runpod", name="runpod", key="rk-1")
    set_grant(tmp_path, "api", "runpod", "runpod-expert", True)
    save_ssh(
        tmp_path,
        {
            "label": "pod",
            "host": "pod.example",
            "username": "root",
            "private_key": "ssh-key",
            "pod_id": "pod1",
            "agents": ["runpod-expert"],
        },
    )
    return tmp_path


def test_api_and_ssh_secrets_are_masked_and_grants_skip_captain(tmp_path):
    home = _home(tmp_path)
    public = public_store(home)
    blob = json.dumps(public)
    assert "rk-1" not in blob
    assert "ssh-key" not in blob
    assert public["apis"][0]["saved"] is True
    assert public["ssh"][0]["loras_dir"] == "/workspace/ComfyUI/models/loras"
    assert granted_api(home, "runpod-expert", "runpod") == "rk-1"
    with pytest.raises(LinkError):
        set_grant(home, "api", "runpod", "captain-first-mate", True)
    assert "captain-first-mate" not in json.dumps(public_store(home))


def test_lora_registry_seeds_defaults_and_pending_sync(tmp_path):
    rows = load_loras(tmp_path)
    names = {row["name"] for row in rows}
    assert names == {"Sophie Bennet", "Nerd Greta"}
    greta = next(row for row in rows if row["id"] == "greta")
    assert greta["urn"].endswith("3069343@3495582")
    assert greta["status"] == "pending"
    folder = tmp_path / "loras"
    folder.mkdir()
    (folder / "nerd_greta.safetensors").write_bytes(b"lora")
    save_ssh(
        tmp_path,
        {"label": "pod", "host": "pod.example", "username": "root", "password": "pw-1", "agents": ["runpod-expert"]},
    )

    def runner(argv, check=False, capture_output=True, text=True):
        del check, capture_output, text
        assert "scp" == argv[0]
        assert "ssh-key" not in " ".join(argv) and "pw-1" not in " ".join(str(part) for part in argv)

        class Done:
            returncode = 0

        return Done()

    synced = sync_lora(tmp_path, greta, "runpod-expert", runner=runner, pod_running=True)
    assert synced["status"] == "synced"
    pending = sync_pending(tmp_path, "runpod-expert", runner=runner, pod_running=False)
    assert pending
    assert all(row["status"] == "pending" for row in pending)


def test_workflow_builders_and_video_suffix(tmp_path):
    sophie = image_workflow({"base": "sdxl", "filename": "sophie_bennet.safetensors"}, "Sophie Bennet, portrait")
    greta = image_workflow({"base": "z-image-turbo", "filename": "nerd_greta.safetensors"}, "Nerd Greta, portrait")
    assert sophie["1"]["inputs"]["ckpt_name"].startswith("cyberrealistic")
    assert greta["4"]["inputs"]["lora_name"] == "nerd_greta.safetensors"
    assert greta["9"]["inputs"]["cfg"] == 1.0
    video = video_workflow("source.png", "she turns toward the window")
    assert video["1"]["inputs"]["image"] == "source.png"
    assert video["4"]["inputs"]["unet_name"].startswith("wan2.2_i2v_high_noise")
    folder = tmp_path / "media" / "runpod" / "2026-12-18"
    folder.mkdir(parents=True)
    clip = folder / "clip.mp4"
    clip.write_bytes(b"mp4")
    assert resolve_media(tmp_path, "runpod/2026-12-18/clip.mp4") == clip.resolve()


def test_start_requires_confirm_and_idle_watch_stops(tmp_path, monkeypatch):
    home = _home(tmp_path)
    calls = []

    def opener(request, timeout=30):
        del timeout
        action = ""
        if request.data:
            action = json.loads(request.data.decode()).get("action") or ""
        calls.append((request.full_url, action))
        if request.full_url.endswith("/system_stats"):
            return _Body({"ok": True})
        if request.full_url.endswith("/action"):
            return _Body({})
        return _Body({"status": "RUNNING", "gpu": {"id": "L40"}, "cost": 0.4, "uptimeSeconds": 12})

    assert REST == "https://api.runpod.io/v2"
    with pytest.raises(RunPodError, match="Confirm start"):
        start_pod(home, "runpod-expert", opener=opener, confirm=False)
    started = start_pod(home, "runpod-expert", opener=opener, confirm=True, ssh_runner=lambda *args, **kwargs: None)
    assert started["ready"] is True
    assert started["cost_per_hr"] == 0.4
    assert started["gpu"] == "L40"
    assert started["status"] == "RUNNING"
    touch_activity(home, "pod1", now=100)
    stopped = idle_watch(home, "runpod-expert", opener=opener, now=100 + 16 * 60, idle_minutes=15)
    assert stopped == ["pod1"]
    assert idle_watch(home, "runpod-expert", opener=opener, now=100 + 16 * 60 + 8, idle_minutes=15) == []
    assert any(url == f"{REST}/pods/pod1/action" and action == "stop" for url, action in calls)
    assert any(url == f"{REST}/pods/pod1" for url, _action in calls)
    stop_pod(home, "runpod-expert", opener=opener)
    assert any(action == "start" for _url, action in calls)


def test_pod_status_falls_back_to_v1_fields(tmp_path):
    home = _home(tmp_path)

    def opener(request, timeout=30):
        del timeout
        if request.full_url.endswith("/system_stats"):
            return _Body({"ok": True})
        return _Body({"desiredStatus": "EXITED", "gpuTypeId": "A40", "costPerHr": 0.2})

    status = pod_status(home, "runpod-expert", opener=opener)
    assert status["status"] == "EXITED"
    assert status["gpu"] == "A40"
    assert status["cost_per_hr"] == 0.2


def test_last_talked_at_is_stored_and_listed(tmp_path):
    if mark_agent_talked is None or load_agent_activity is None:
        pytest.skip("live agent-activity helpers are not on this branch")
    home = tmp_path / "hermes"
    home.mkdir()
    stamp = mark_agent_talked(home, "developer", stamp="2026-12-19T00:01:00Z")
    assert stamp == "2026-12-19T00:01:00Z"
    mark_agent_talked(home, "captain-first-mate", stamp="2026-12-19T00:02:00Z")
    path = home / "swarm-bot" / "agent-activity.json"
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o640
    saved = load_agent_activity(home)
    assert saved["developer"] == "2026-12-19T00:01:00Z"
    assert "captain-first-mate" not in saved
    directory = AgentDirectory(tmp_path / "agents.json", tmp_path / "sessions.json", hermes_home=home)
    rows = {row["id"]: row for row in directory.list_public()}
    assert rows["developer"]["last_talked_at"] == "2026-12-19T00:01:00Z"
    assert rows["general"]["last_talked_at"] == ""
    assert "captain-first-mate" not in rows
    page = Path(__file__).resolve().parents[1] / "web" / "swarm-bot"
    html = (page / "index.html").read_text(encoding="utf-8")
    script = (page / "app.js").read_text(encoding="utf-8")
    assert 'data-info="apis"' in html
    assert "APIs & SSH" in html
    assert "const linkGrant" in script
    assert "last_talked_at" in script
    assert "linkSectionsHtml()" not in script.split("function appsHtml()", 1)[1].split("function apisHtml()", 1)[0]
    assert 'const CACHE = "swarm-bot-67"' in (page / "sw.js").read_text(encoding="utf-8")
    assert 'name="api-token"' in script
    assert 'name="ssh-secret"' in script
    assert "ssh-advanced" in script
    assert "Show secret" in script
    assert 'autocomplete="new-password"' in script
    html = (page / "index.html").read_text(encoding="utf-8")
    assert 'data-secret-toggle' in html


def test_ssh_saves_with_only_label_and_private_key(tmp_path):
    saved = save_ssh(tmp_path, {"label": "RunPod SSH", "private_key": "ssh-key-only"})
    assert saved["label"] == "RunPod SSH"
    assert saved["host"] == ""
    assert saved["username"] == ""
    assert saved["saved"] is True
    assert "ssh-key-only" not in json.dumps(public_store(tmp_path))
    row = granted_ssh(tmp_path, "runpod-expert")
    assert row is None
    set_grant(tmp_path, "ssh", saved["id"], "runpod-expert", True)
    stored = granted_ssh(tmp_path, "runpod-expert")
    assert stored["private_key"] == "ssh-key-only"
    assert not stored.get("host")
    assert not stored.get("username")


def test_resolve_runpod_ssh_proxy_when_host_missing(tmp_path):
    save_api(tmp_path, ident="runpod", name="runpod", key="rk-1")
    set_grant(tmp_path, "api", "runpod", "runpod-expert", True)
    save_ssh(tmp_path, {"label": "RunPod SSH", "private_key": "ssh-key-only", "agents": ["runpod-expert"]})
    calls = []

    def opener(request, timeout=30):
        del timeout
        calls.append(request.full_url)
        if request.full_url == f"{REST}/pods":
            return _Body({"pods": [{"id": "pod9", "status": "RUNNING"}]})
        if request.full_url == f"{REST}/pods/pod9":
            return _Body({
                "id": "pod9",
                "status": "RUNNING",
                "ssh": {
                    "proxy": {"host": "ssh.runpod.io", "port": 22, "username": "pod9-64411eb2"},
                    "direct": None,
                },
            })
        return _Body({})

    resolved = resolve_ssh(tmp_path, "runpod-expert", opener=opener)
    assert resolved["host"] == "ssh.runpod.io"
    assert resolved["port"] == 22
    assert resolved["username"] == "pod9-64411eb2"
    assert resolved["pod_id"] == "pod9"
    assert f"{REST}/pods" in calls
    seen = {}

    def runner(argv, check=False, capture_output=True, text=True):
        del check, capture_output, text
        seen["argv"] = argv

        class Done:
            returncode = 0
            stdout = "ok"
            stderr = ""

        return Done()

    assert ssh_exec(tmp_path, "runpod-expert", "nvidia-smi", opener=opener, runner=runner) == "ok"
    assert "pod9-64411eb2@ssh.runpod.io" in seen["argv"]
    assert "ssh-key-only" not in " ".join(seen["argv"])


def test_generate_images_saves_media_and_hides_paths(tmp_path):
    home = _home(tmp_path)

    def opener(request, timeout=30):
        del timeout
        url = request.full_url
        if url.endswith("/prompt"):
            return _Body({"prompt_id": "job-1"})
        if "/history/" in url:
            return _Body({"job-1": {"outputs": {"8": {"images": [{"filename": "herdz.png"}]}}}})
        if "/view?" in url:
            return _Body(b"\x89PNG\r\n")
        return _Body({})

    result = generate_images(home, "runpod-expert", ["Nerd Greta, portrait"], opener=opener, lora_name="greta", base_url="https://pod.example")
    assert result["paths"]
    assert "[[herdz-image:runpod/" in result["text"]
    assert "/opt/data/" not in result["text"]
    assert Path(result["paths"][0]).is_file()


def test_link_store_uses_readable_path_and_falls_back_to_secrets(tmp_path):
    legacy = tmp_path / "secrets" / "link-store.json"
    legacy.parent.mkdir()
    legacy.write_text(
        json.dumps({"apis": [{"id": "runpod", "name": "runpod", "key": "legacy-key", "agents": ["runpod-expert"]}], "ssh": []}),
        encoding="utf-8",
    )
    assert granted_api(tmp_path, "runpod-expert", "runpod") == "legacy-key"
    save_api(tmp_path, ident="openai", name="openai", key="oa-1", grant_agent="developer")
    path = store_path(tmp_path)
    assert path == tmp_path / "link-store" / "link-store.json"
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert "legacy-key" in path.read_text(encoding="utf-8")
    assert granted_api(tmp_path, "developer", "openai") == "oa-1"
    assert "oa-1" not in json.dumps(public_store(tmp_path))


def test_runpod_api_matches_named_key_and_save_auto_grants(tmp_path):
    saved = save_api(tmp_path, ident="", name="runpod API", key="rk-named", grant_agent="developer")
    assert saved["id"] == "runpod-api"
    assert "developer" in saved["agents"]
    assert granted_api(tmp_path, "developer", "runpod") == ""
    assert granted_api_named(tmp_path, "developer", "runpod") == "rk-named"
    ssh = save_ssh(tmp_path, {"label": "RunPod SSH", "private_key": "ssh-only", "agent": "developer"})
    assert "developer" in ssh["agents"]
    assert granted_ssh(tmp_path, "developer")["private_key"] == "ssh-only"
    captain = save_api(tmp_path, ident="other", name="other", key="k2", grant_agent="captain-first-mate")
    assert "captain-first-mate" not in captain["agents"]


def test_idle_default_is_three_hours_and_failed_stop_is_quiet(tmp_path):
    from hermes_swarm.runpod_gen import IDLE_DEFAULT

    assert IDLE_DEFAULT == 180
    home = _home(tmp_path)
    calls = []

    def opener(request, timeout=30):
        del timeout
        action = ""
        if request.data:
            action = json.loads(request.data.decode()).get("action") or ""
        calls.append((request.full_url, action))
        if request.full_url.endswith("/action"):
            raise RunPodError("stop failed")
        if request.full_url.endswith("/system_stats"):
            return _Body({"ok": True})
        return _Body({"status": "RUNNING"})

    touch_activity(home, "pod1", now=100)
    assert idle_watch(home, "runpod-expert", opener=opener, now=100 + 16 * 60) == []
    assert idle_watch(home, "runpod-expert", opener=opener, now=100 + 31 * 60) == []
    assert idle_watch(home, "runpod-expert", opener=opener, now=100 + 179 * 60) == []
    assert idle_watch(home, "runpod-expert", opener=opener, now=100 + 181 * 60) == []
    assert idle_watch(home, "runpod-expert", opener=opener, now=100 + 181 * 60 + 8) == []
    assert sum(1 for _url, action in calls if action == "stop") == 1


def test_idle_watch_skips_a_pod_that_is_already_stopped(tmp_path):
    home = _home(tmp_path)
    calls = []

    def opener(request, timeout=30):
        del timeout
        calls.append(request.full_url)
        if request.full_url.endswith("/system_stats"):
            return _Body({"ok": True})
        return _Body({"status": "EXITED"})

    touch_activity(home, "pod1", now=100)
    assert idle_watch(home, "runpod-expert", opener=opener, now=100 + 181 * 60) == []
    assert idle_watch(home, "runpod-expert", opener=opener, now=100 + 190 * 60) == []
    assert not any(url.endswith("/action") for url in calls)


def test_ssh_key_body_gets_armor_and_fingerprint_is_rejected(tmp_path):
    from hermes_swarm.link_store import normalize_ssh_private_key

    body = "\n".join(["A" * 64, "B" * 64, "C" * 64, "D" * 64, "E" * 20])
    saved = save_ssh(tmp_path, {"label": "RunPod SSH", "private_key": body, "agent": "developer"})
    stored = granted_ssh(tmp_path, "developer")["private_key"]
    assert stored.startswith("-----BEGIN " + "OPENSSH PRIVATE KEY-----\n")
    assert stored.rstrip().endswith("-----END " + "OPENSSH PRIVATE KEY-----")
    assert "A" * 64 in stored
    assert saved["saved"] is True
    with pytest.raises(LinkError, match="fingerprint"):
        save_ssh(tmp_path, {"label": "RunPod SSH", "private_key": "SHA256:4FjI12aiwM978NqhsmDbC7i+hU9vFBJKoGLfouQBbYY"})
    with pytest.raises(LinkError, match="fingerprint"):
        normalize_ssh_private_key("SHA256:abc")

