"""Paid Media Expert: Meta reads, DRE 2.0, shadow recommendations, guardrails.

Shadow mode is the default and blocks every mutating Meta Marketing API call.
Hard guardrails stay active even after an operator graduates to live writes.
Tokens are read from the environment or the HERDZ vault and never returned.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import mimetypes
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

GRAPH_BASE = "https://graph.facebook.com/v21.0"
AGENT_ID = "paid-media-expert"
WINUP_NET = 0.94
DIOGO_SHARE = 0.50
DEFAULT_MAX_DAILY_BUDGET_USD = 50.0
DEFAULT_MAX_BUDGET_INCREASE_PCT = 30.0
DEFAULT_SHEET_ID = "12kXq32nbOp42_TZtTX8qYjc4WZmB9YHMYHSgvoIkrm4"
ORGANIC_MARKERS = ("mooseymoo1", "9223964000")
TOKEN_ENV_NAMES = (
    "META_ACCESS_TOKEN",
    "META_TOKEN_CY",
    "META_SYSTEM_TOKEN_LOVEZ",
    "META_ACCESS_TOKEN_CHLOE",
)
COMPARISON_STATUSES = ("pending", "matched_grokbot", "diverged", "approved", "rejected")
LIVE_APPROVAL_PHRASE = "GRADUATE TO LIVE"
CREATE_KINDS = {"campaign", "adset", "ad", "campaigns", "adsets", "ads"}
WRITE_METHODS = {"POST", "DELETE", "PUT", "PATCH"}

DEFAULT_ACCOUNTS = (
    {"id": "act_1640155101145073", "bm": "BM Diogo Veiga 2.0", "bm_id": "", "currency": "USD", "token_env": "META_ACCESS_TOKEN"},
    {"id": "act_2629711987546339", "bm": "BM Diogo Veiga 2.0", "bm_id": "", "currency": "USD", "token_env": "META_ACCESS_TOKEN"},
    {"id": "act_2599802627139899", "bm": "BM Diogo Veiga 2.0", "bm_id": "", "currency": "USD", "token_env": "META_TOKEN_CY"},
    {"id": "act_2967348526977669", "bm": "BM Diogo Veiga 2.0", "bm_id": "", "currency": "USD", "token_env": "META_ACCESS_TOKEN_CHLOE"},
    {"id": "act_1621161625904665", "bm": "BM LovezCloset Media", "bm_id": "4573103199502207", "currency": "BRL", "token_env": "META_SYSTEM_TOKEN_LOVEZ"},
    {"id": "act_2419457785488307", "bm": "BM LovezCloset Media", "bm_id": "4573103199502207", "currency": "BRL", "token_env": "META_SYSTEM_TOKEN_LOVEZ"},
    {"id": "act_2227592081482540", "bm": "BM LovezCloset Media", "bm_id": "4573103199502207", "currency": "BRL", "token_env": "META_SYSTEM_TOKEN_LOVEZ"},
)

Opener = Callable[..., Any]
_COLLECTOR_LOCK = threading.Lock()
_COLLECTOR_STARTED = False


class PaidMediaError(ValueError):
    """A paid-media request cannot be completed."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def data_dir(home: Path | None = None) -> Path:
    override = os.environ.get("HERDZ_PAID_MEDIA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if home is not None:
        return Path(home) / "swarm-bot" / "paid-media"
    swarm_home = os.environ.get("HERMES_SWARM_HOME", "").strip()
    if swarm_home:
        return Path(swarm_home) / "swarm-bot" / "paid-media"
    return Path("/srv/hermes/swarm-bot/paid-media")


def default_config() -> dict[str, Any]:
    return {
        "shadow_mode": True,
        "shadow_campaign_ids": [],
        "shadow_ad_account_ids": [],
        "max_daily_budget_usd": DEFAULT_MAX_DAILY_BUDGET_USD,
        "max_budget_increase_pct": DEFAULT_MAX_BUDGET_INCREASE_PCT,
        "collect_interval_seconds": 900,
        "gam_sheet_id": DEFAULT_SHEET_ID,
        "brl_usd_rate": 0.0,
        "paused_only_creation": True,
        "delete_disabled": True,
        "accounts": [dict(row) for row in DEFAULT_ACCOUNTS],
        "cpa_alert_usd": 20.0,
        "spend_spike_mult": 2.0,
        "ctr_drop_pct": 50.0,
        "winner_roi_pct": 30.0,
    }


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o750)
    except OSError:
        pass
    return path


def config_path(home: Path | None = None) -> Path:
    return data_dir(home) / "config.json"


def recommendations_path(home: Path | None = None) -> Path:
    return data_dir(home) / "shadow-recommendations.jsonl"


def alerts_path(home: Path | None = None) -> Path:
    return data_dir(home) / "alerts.jsonl"


def gam_path(home: Path | None = None) -> Path:
    return data_dir(home) / "gam-snapshots.jsonl"


def insights_path(home: Path | None = None) -> Path:
    return data_dir(home) / "insights-latest.json"


def load_config(home: Path | None = None) -> dict[str, Any]:
    path = config_path(home)
    cfg = default_config()
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        if isinstance(raw, dict):
            cfg.update({key: raw[key] for key in raw if key in cfg or key == "accounts"})
            if isinstance(raw.get("accounts"), list) and raw["accounts"]:
                cfg["accounts"] = [row for row in raw["accounts"] if isinstance(row, dict) and row.get("id")]
    cfg["shadow_mode"] = bool(cfg.get("shadow_mode", True))
    cfg["paused_only_creation"] = True
    cfg["delete_disabled"] = True
    cfg["max_daily_budget_usd"] = float(cfg.get("max_daily_budget_usd") or DEFAULT_MAX_DAILY_BUDGET_USD)
    cfg["max_budget_increase_pct"] = float(cfg.get("max_budget_increase_pct") or DEFAULT_MAX_BUDGET_INCREASE_PCT)
    cfg["shadow_campaign_ids"] = [str(item) for item in (cfg.get("shadow_campaign_ids") or []) if str(item).strip()]
    cfg["shadow_ad_account_ids"] = [str(item) for item in (cfg.get("shadow_ad_account_ids") or []) if str(item).strip()]
    return cfg


def save_config(home: Path | None, updates: Mapping[str, Any], *, confirm_live: bool = False, approval_phrase: str = "") -> dict[str, Any]:
    current = load_config(home)
    incoming = dict(updates)
    if "shadow_mode" in incoming:
        wanted = bool(incoming["shadow_mode"])
        if current.get("shadow_mode", True) and not wanted:
            if not confirm_live or str(approval_phrase or "").strip() != LIVE_APPROVAL_PHRASE:
                raise PaidMediaError("explicit approval required to leave shadow mode")
        current["shadow_mode"] = wanted
    for key in (
        "shadow_campaign_ids",
        "shadow_ad_account_ids",
        "max_daily_budget_usd",
        "max_budget_increase_pct",
        "collect_interval_seconds",
        "gam_sheet_id",
        "brl_usd_rate",
        "cpa_alert_usd",
        "spend_spike_mult",
        "ctr_drop_pct",
        "winner_roi_pct",
        "accounts",
    ):
        if key in incoming:
            current[key] = incoming[key]
    current["paused_only_creation"] = True
    current["delete_disabled"] = True
    folder = _ensure_dir(data_dir(home))
    path = folder / "config.json"
    path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o640)
    except OSError:
        pass
    return load_config(home)


def ensure_runtime(home: Path | None = None) -> Path:
    folder = _ensure_dir(data_dir(home))
    path = folder / "config.json"
    if not path.is_file():
        path.write_text(json.dumps(default_config(), indent=2) + "\n", encoding="utf-8")
        try:
            path.chmod(0o640)
        except OSError:
            pass
    for name in ("shadow-recommendations.jsonl", "alerts.jsonl", "gam-snapshots.jsonl"):
        target = folder / name
        if not target.is_file():
            target.write_text("", encoding="utf-8")
    if home is not None:
        _ensure_profile(Path(home))
    return folder


def _profile_owner() -> tuple[int, int]:
    try:
        uid = int(os.environ.get("HERMES_PROFILE_UID", "10000"))
    except ValueError:
        uid = 10000
    try:
        gid = int(os.environ.get("HERMES_PROFILE_GID", "10000"))
    except ValueError:
        gid = 10000
    return uid, gid


def _chown_profile_tree(dest: Path) -> None:
    if os.geteuid() != 0:
        return
    uid, gid = _profile_owner()
    paths = [dest, *dest.rglob("*")]
    for path in paths:
        try:
            os.chown(path, uid, gid)
        except OSError:
            pass


def _ensure_profile(home: Path) -> None:
    dest = home / "profiles" / AGENT_ID
    if (dest / "SOUL.md").is_file() or (dest / "config.yaml").is_file():
        _chown_profile_tree(dest)
        return
    try:
        from hermes_swarm.paths import profiles_dir

        source = profiles_dir() / AGENT_ID
    except Exception:
        return
    if not source.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "SOUL.md").write_text("# Paid Media Expert\n\nShadow-mode paid media specialist.\n", encoding="utf-8")
        _chown_profile_tree(dest)
        return
    dest.mkdir(parents=True, exist_ok=True)
    for item in source.rglob("*"):
        if item.is_dir():
            continue
        rel = item.relative_to(source)
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(item.read_bytes())
    _chown_profile_tree(dest)


def _read_env_file(name: str, path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip() == name:
            return value.strip().strip("'\"")
    return ""


def read_token(name: str, home: Path | None = None) -> str:
    try:
        from hermes_swarm.secrets_vault import lookup_secret

        found = lookup_secret(name, home)
        if found:
            return found
    except Exception:
        pass
    value = os.environ.get(name, "").strip()
    if value:
        return value
    candidates: list[Path] = []
    if home is not None:
        candidates.extend([Path(home) / ".env", Path(home) / "secrets" / "hermes.env", Path(home) / ".env.local"])
    swarm_home = os.environ.get("HERMES_SWARM_HOME", "").strip()
    if swarm_home:
        candidates.append(Path(swarm_home) / ".env")
    candidates.append(Path("/srv/hermes/.env"))
    for path in candidates:
        found = _read_env_file(name, path)
        if found:
            return found
    return ""


def token_status(home: Path | None = None) -> dict[str, bool]:
    return {name: bool(read_token(name, home)) for name in TOKEN_ENV_NAMES}


def any_token(home: Path | None = None) -> bool:
    return any(token_status(home).values())


def redact_secrets(payload: Any, home: Path | None = None) -> Any:
    secrets = [read_token(name, home) for name in TOKEN_ENV_NAMES]
    secrets = [item for item in secrets if item]
    telegram = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if telegram:
        secrets.append(telegram)

    def scrub(value: Any) -> Any:
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                lowered = str(key).lower()
                sensitive = lowered in {"token", "secret", "password", "authorization", "access_token"} or lowered.endswith("_token")
                if sensitive and isinstance(item, str) and item and item not in TOKEN_ENV_NAMES:
                    out[key] = "[redacted]"
                else:
                    out[key] = scrub(item)
            return out
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, str):
            text = value
            for secret in secrets:
                if secret and secret in text:
                    text = text.replace(secret, "[redacted]")
            return text
        return value

    return scrub(payload)


def dre_2_0(gam_gross: float, meta_spend: float) -> dict[str, float]:
    gross = float(gam_gross or 0.0)
    spend = float(meta_spend or 0.0)
    net_revenue = gross * WINUP_NET
    profit = net_revenue - spend
    roi_pct = (profit / spend * 100.0) if spend > 0 else 0.0
    return {
        "gam_gross": round(gross, 6),
        "net_revenue": round(net_revenue, 6),
        "meta_spend": round(spend, 6),
        "profit": round(profit, 6),
        "roi_pct": round(roi_pct, 6),
        "diogo_share": round(profit * DIOGO_SHARE, 6),
    }


def _is_organic(label: str) -> bool:
    text = (label or "").casefold()
    return any(marker in text for marker in ORGANIC_MARKERS)


def _money(value: Any) -> float:
    if value is None:
        return 0.0
    text = str(value).strip()
    if not text:
        return 0.0
    text = text.replace("$", "").replace("R$", "").replace(",", "")
    try:
        return float(text)
    except ValueError:
        return 0.0


def parse_gam_csv(text: str) -> dict[str, Any]:
    raw = (text or "").lstrip("\ufeff")
    if not raw.strip():
        raise PaidMediaError("GAM CSV is empty")
    sample = raw[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(raw), dialect=dialect)
    if not reader.fieldnames:
        raise PaidMediaError("GAM CSV has no header")
    fields = [str(name or "").strip() for name in reader.fieldnames]
    lowered = {name.casefold(): name for name in fields}

    def pick(*aliases: str) -> str:
        for alias in aliases:
            if alias in lowered:
                return lowered[alias]
        for key, original in lowered.items():
            if any(alias in key for alias in aliases):
                return original
        return ""

    revenue_col = pick("estimated revenue", "revenue", "earnings", "gam_gross", "ad_server_revenue", "total revenue")
    label_cols = [
        pick("site", "site name", "domain"),
        pick("channel", "channel name"),
        pick("ad unit", "ad unit name", "adunit"),
        pick("report", "report id", "report_id"),
        pick("line item", "lineitem"),
    ]
    date_col = pick("date", "day", "snapshot_date")
    if not revenue_col:
        raise PaidMediaError("GAM CSV is missing a revenue column")
    paid = 0.0
    organic = 0.0
    rows = 0
    dates: set[str] = set()
    for row in reader:
        rows += 1
        revenue = _money(row.get(revenue_col))
        labels = " ".join(str(row.get(col) or "") for col in label_cols if col)
        if date_col:
            dates.add(str(row.get(date_col) or "").strip())
        if _is_organic(labels) or _is_organic(" ".join(str(value) for value in row.values())):
            organic += revenue
        else:
            paid += revenue
    return {
        "rows": rows,
        "gam_gross": round(paid, 6),
        "organic_excluded_usd": round(organic, 6),
        "dates": sorted(item for item in dates if item),
        "source": "csv",
    }


def import_gam_csv(home: Path | None, text: str, *, source: str = "csv") -> dict[str, Any]:
    parsed = parse_gam_csv(text)
    parsed["source"] = source
    parsed["imported_at"] = utc_now()
    _append_jsonl(gam_path(home), parsed)
    return parsed


def import_gam_snapshot(home: Path | None, snapshot: Mapping[str, Any]) -> dict[str, Any]:
    gross = _money(snapshot.get("gam_gross") or snapshot.get("revenue") or snapshot.get("gross"))
    organic = _money(snapshot.get("organic_excluded_usd") or snapshot.get("organic") or 0)
    label = str(snapshot.get("label") or snapshot.get("site") or snapshot.get("channel") or "")
    if _is_organic(label):
        organic += gross
        gross = 0.0
    row = {
        "rows": 1,
        "gam_gross": round(gross, 6),
        "organic_excluded_usd": round(organic, 6),
        "dates": [str(snapshot.get("date") or utc_now()[:10])],
        "source": "manual",
        "imported_at": utc_now(),
        "note": str(snapshot.get("note") or "")[:240],
    }
    _append_jsonl(gam_path(home), row)
    return row


def latest_gam(home: Path | None = None) -> dict[str, Any]:
    rows = _read_jsonl(gam_path(home))
    if not rows:
        return {"gam_gross": 0.0, "organic_excluded_usd": 0.0, "rows": 0, "source": "", "imported_at": ""}
    return rows[-1]


def fetch_sheet_csv(sheet_id: str, *, opener: Opener | None = None) -> str:
    ident = (sheet_id or DEFAULT_SHEET_ID).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", ident):
        raise PaidMediaError("GAM sheet id is invalid")
    url = f"https://docs.google.com/spreadsheets/d/{ident}/export?format=csv"
    request = urllib.request.Request(url, headers={"User-Agent": "HERDZ-PaidMedia/1.0"})
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=30) as response:
            raw = response.read()
    except Exception as exc:
        raise PaidMediaError("GAM sheet is not readable") from exc
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    if "<html" in text[:200].lower():
        raise PaidMediaError("GAM sheet is not readable")
    return text


def _append_jsonl(path: Path, row: Mapping[str, Any]) -> None:
    _ensure_dir(path.parent)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    _ensure_dir(path.parent)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def list_recommendations(home: Path | None = None, *, limit: int = 80) -> list[dict[str, Any]]:
    rows = _read_jsonl(recommendations_path(home))
    return rows[-limit:]


def list_alerts(home: Path | None = None, *, limit: int = 40) -> list[dict[str, Any]]:
    return _read_jsonl(alerts_path(home))[-limit:]


def set_comparison_status(home: Path | None, rec_id: str, status: str) -> dict[str, Any]:
    wanted = str(status or "").strip()
    if wanted not in COMPARISON_STATUSES:
        raise PaidMediaError("unknown comparison status")
    path = recommendations_path(home)
    rows = _read_jsonl(path)
    found = None
    for row in rows:
        if str(row.get("id") or "") == rec_id:
            row["comparison_status"] = wanted
            row["compared_at"] = utc_now()
            found = row
            break
    if found is None:
        raise PaidMediaError("recommendation not found")
    _write_jsonl(path, rows)
    return found


def force_paused_creation(payload: Mapping[str, Any] | None, *, kind: str = "") -> dict[str, Any]:
    body = dict(payload or {})
    creating = kind.casefold() in CREATE_KINDS or str(body.get("kind") or "").casefold() in CREATE_KINDS
    status = str(body.get("status") or "").upper()
    if creating or status:
        if creating or status in {"ACTIVE", "PAUSED", "CAMPAIGN_PAUSED"}:
            if creating:
                body["status"] = "PAUSED"
                body["forced_paused"] = True
    return body


def budget_to_usd(amount: float, currency: str, cfg: Mapping[str, Any]) -> float:
    value = float(amount or 0.0)
    if str(currency or "USD").upper() == "BRL":
        rate = float(cfg.get("brl_usd_rate") or 0.0)
        if rate > 0:
            return value / rate
    return value


def enforce_guardrails(
    *,
    method: str,
    path: str,
    payload: Mapping[str, Any] | None,
    current_budget: float = 0.0,
    currency: str = "USD",
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    config = dict(cfg or default_config())
    verb = (method or "GET").upper()
    target = (path or "").lower()
    body = dict(payload or {})
    if verb == "DELETE" or str(body.get("status") or "").upper() in {"DELETED", "ARCHIVED", "DELETE"}:
        raise PaidMediaError("delete operations are hard-disabled")
    if "delete" in target.split("/")[-1:]:
        raise PaidMediaError("delete operations are hard-disabled")
    creating = any(part in target for part in ("/campaigns", "/adsets", "/ads")) and verb == "POST" and not re.search(r"/\d+$", target.rstrip("/"))
    kind = ""
    if creating:
        if target.rstrip("/").endswith("/campaigns"):
            kind = "campaign"
        elif target.rstrip("/").endswith("/adsets"):
            kind = "adset"
        elif target.rstrip("/").endswith("/ads"):
            kind = "ad"
        body = force_paused_creation(body, kind=kind)
        if str((payload or {}).get("status") or "").upper() == "ACTIVE":
            body["status"] = "PAUSED"
            body["forced_paused"] = True
    proposed_budget = body.get("daily_budget", body.get("daily_budget_usd"))
    if proposed_budget is not None and proposed_budget != "":
        # Meta daily_budget is in minor units when it is an integer-like cent amount.
        raw = float(proposed_budget)
        major = raw / 100.0 if raw >= 1000 and float(proposed_budget) == int(raw) else raw
        usd = budget_to_usd(major, currency, config)
        cap = float(config.get("max_daily_budget_usd") or DEFAULT_MAX_DAILY_BUDGET_USD)
        if usd > cap + 1e-9:
            raise PaidMediaError(f"daily budget ${usd:.2f} exceeds cap ${cap:.2f}")
        current_usd = budget_to_usd(float(current_budget or 0.0), currency, config)
        if current_usd > 0 and usd > current_usd:
            increase_pct = ((usd - current_usd) / current_usd) * 100.0
            max_pct = float(config.get("max_budget_increase_pct") or DEFAULT_MAX_BUDGET_INCREASE_PCT)
            if increase_pct > max_pct + 1e-9:
                raise PaidMediaError(f"budget increase {increase_pct:.1f}% exceeds cap {max_pct:.1f}%")
        body["daily_budget_usd"] = round(usd, 4)
    return body


def _account_token(account: Mapping[str, Any], home: Path | None) -> str:
    preferred = str(account.get("token_env") or "")
    if preferred:
        found = read_token(preferred, home)
        if found:
            return found
    for name in TOKEN_ENV_NAMES:
        found = read_token(name, home)
        if found:
            return found
    return ""


class MetaClient:
    """Minimal Marketing API v21.0 client. Writes honor shadow mode and guardrails."""

    def __init__(self, home: Path | None = None, *, opener: Opener | None = None) -> None:
        self.home = home
        self.opener = opener or urllib.request.urlopen
        self.cfg = load_config(home)

    def reload(self) -> None:
        self.cfg = load_config(self.home)

    def _url(self, path: str, query: Mapping[str, Any] | None = None) -> str:
        clean = path if path.startswith("http") else f"{GRAPH_BASE}/{path.lstrip('/')}"
        if query:
            clean += ("&" if "?" in clean else "?") + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        return clean

    def request(
        self,
        method: str,
        path: str,
        *,
        token: str,
        query: Mapping[str, Any] | None = None,
        payload: Mapping[str, Any] | None = None,
        current_budget: float = 0.0,
        currency: str = "USD",
        reasoning: str = "",
        projected_impact: str = "",
        campaign_id: str = "",
        adset_id: str = "",
    ) -> dict[str, Any]:
        verb = (method or "GET").upper()
        if verb in WRITE_METHODS:
            return self.mutate(
                verb,
                path,
                token=token,
                payload=payload,
                current_budget=current_budget,
                currency=currency,
                reasoning=reasoning,
                projected_impact=projected_impact,
                campaign_id=campaign_id,
                adset_id=adset_id,
            )
        if not token:
            raise PaidMediaError("Meta token is missing")
        request = urllib.request.Request(
            self._url(path, query),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with self.opener(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise PaidMediaError(f"Meta read failed ({exc.code})") from None
        except Exception as exc:
            raise PaidMediaError("Meta is offline") from exc
        try:
            data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
        except json.JSONDecodeError as exc:
            raise PaidMediaError("Meta returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise PaidMediaError("Meta returned an unexpected payload")
        return data

    def mutate(
        self,
        method: str,
        path: str,
        *,
        token: str,
        payload: Mapping[str, Any] | None = None,
        current_budget: float = 0.0,
        currency: str = "USD",
        reasoning: str = "",
        projected_impact: str = "",
        campaign_id: str = "",
        adset_id: str = "",
        action: str = "",
    ) -> dict[str, Any]:
        self.reload()
        body = enforce_guardrails(
            method=method,
            path=path,
            payload=payload,
            current_budget=current_budget,
            currency=currency,
            cfg=self.cfg,
        )
        rec = record_recommendation(
            self.home,
            action=action or _action_name(method, path, body),
            campaign_id=campaign_id or str(body.get("campaign_id") or ""),
            adset_id=adset_id or str(body.get("adset_id") or body.get("id") or ""),
            reasoning=reasoning or "Proposed Meta mutation",
            projected_impact=projected_impact,
            payload={"method": method.upper(), "path": path, "body": {k: v for k, v in body.items() if k != "forced_paused"}},
            extra={"forced_paused": bool(body.get("forced_paused")), "shadow_mode": bool(self.cfg.get("shadow_mode", True))},
        )
        if self.cfg.get("shadow_mode", True):
            return {"ok": True, "sent": False, "shadow_mode": True, "recommendation": rec}
        if not token:
            raise PaidMediaError("Meta token is missing")
        encoded = urllib.parse.urlencode({k: v for k, v in body.items() if k not in {"forced_paused", "daily_budget_usd"} and not isinstance(v, (dict, list))}).encode()
        request = urllib.request.Request(
            self._url(path),
            data=encoded if method.upper() != "GET" else None,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method=method.upper(),
        )
        try:
            with self.opener(request, timeout=30) as response:
                raw = response.read()
        except Exception as exc:
            raise PaidMediaError("Meta write failed") from exc
        try:
            data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw) or "{}")
        except json.JSONDecodeError:
            data = {"raw": "unparsed"}
        rec["sent"] = True
        return {"ok": True, "sent": True, "shadow_mode": False, "result": data, "recommendation": rec}

    def get_account(self, account_id: str, token: str) -> dict[str, Any]:
        return self.request("GET", account_id, token=token, query={"fields": "id,name,currency,account_status,amount_spent"})

    def get_campaigns(self, account_id: str, token: str) -> list[dict[str, Any]]:
        data = self.request(
            "GET",
            f"{account_id}/campaigns",
            token=token,
            query={"fields": "id,name,status,effective_status,daily_budget,objective", "limit": 100},
        )
        rows = data.get("data")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def get_adsets(self, account_id: str, token: str) -> list[dict[str, Any]]:
        data = self.request(
            "GET",
            f"{account_id}/adsets",
            token=token,
            query={"fields": "id,name,status,effective_status,daily_budget,campaign_id", "limit": 100},
        )
        rows = data.get("data")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def get_ads(self, account_id: str, token: str) -> list[dict[str, Any]]:
        data = self.request(
            "GET",
            f"{account_id}/ads",
            token=token,
            query={"fields": "id,name,status,effective_status,adset_id,campaign_id", "limit": 100},
        )
        rows = data.get("data")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def get_insights(self, object_id: str, token: str, *, date_preset: str = "today") -> list[dict[str, Any]]:
        data = self.request(
            "GET",
            f"{object_id}/insights",
            token=token,
            query={
                "fields": "spend,impressions,clicks,ctr,cpc,cpm,actions,action_values,campaign_id,adset_id,ad_id,account_id",
                "date_preset": date_preset,
                "limit": 100,
            },
        )
        rows = data.get("data")
        return [parse_insight_row(row) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def _multipart(self, path: str, *, token: str, fields: Mapping[str, str], file_field: str, file_path: Path) -> dict[str, Any]:
        boundary = "----herdzpaidmedia"
        filename = file_path.name
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        chunks: list[bytes] = []
        for key, value in fields.items():
            chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode())
        chunks.append(
            (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode()
            + file_path.read_bytes()
            + b"\r\n"
        )
        chunks.append(f"--{boundary}--\r\n".encode())
        request = urllib.request.Request(
            self._url(path),
            data=b"".join(chunks),
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with self.opener(request, timeout=60) as response:
                raw = response.read()
        except Exception as exc:
            raise PaidMediaError("Meta creative upload failed") from exc
        try:
            data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw) or "{}")
        except json.JSONDecodeError as exc:
            raise PaidMediaError("Meta returned invalid JSON") from exc
        return data if isinstance(data, dict) else {}

    def upload_ad_image(self, account_id: str, file_path: Path, *, token: str) -> dict[str, Any]:
        self.reload()
        if self.cfg.get("shadow_mode", True):
            raise PaidMediaError("shadow mode blocks Meta writes")
        data = self._multipart(f"{account_id}/adimages", token=token, fields={}, file_field=file_path.name, file_path=file_path)
        images = data.get("images") if isinstance(data.get("images"), dict) else {}
        first = next(iter(images.values()), {}) if images else data
        return first if isinstance(first, dict) else {"hash": str(data.get("hash") or "")}

    def upload_ad_video(self, account_id: str, file_path: Path, *, token: str) -> dict[str, Any]:
        self.reload()
        if self.cfg.get("shadow_mode", True):
            raise PaidMediaError("shadow mode blocks Meta writes")
        return self._multipart(f"{account_id}/advideos", token=token, fields={"name": file_path.name}, file_field="source", file_path=file_path)

    def upload_creative_file(self, account_id: str, file_path: Path, *, token: str) -> dict[str, Any]:
        if file_path.suffix.lower() in VIDEO_SUFFIXES:
            return self.upload_ad_video(account_id, file_path, token=token)
        return self.upload_ad_image(account_id, file_path, token=token)

    def create_ad_creative(
        self,
        account_id: str,
        *,
        token: str,
        name: str,
        page_id: str,
        primary_text: str,
        headline: str,
        destination_url: str,
        call_to_action: str,
        image_hash: str = "",
        video_id: str = "",
        media_type: str = "image",
    ) -> str:
        link_data: dict[str, Any] = {
            "message": primary_text,
            "name": headline,
            "link": destination_url,
            "call_to_action": {"type": call_to_action, "value": {"link": destination_url}},
        }
        if media_type == "video":
            link_data["video_id"] = video_id
        else:
            link_data["image_hash"] = image_hash
        result = self.mutate(
            "POST",
            f"{account_id}/adcreatives",
            token=token,
            payload={"name": name, "object_story_spec": json.dumps({"page_id": page_id, "link_data": link_data})},
            action="create_ad_creative",
        )
        if result.get("shadow_mode"):
            raise PaidMediaError("shadow mode blocks Meta writes")
        created = result.get("result") if isinstance(result.get("result"), dict) else {}
        creative_id = str(created.get("id") or "")
        if not creative_id:
            raise PaidMediaError("Meta did not return a creative id")
        return creative_id

    def create_test_ad(self, account_id: str, adset_id: str, creative_id: str, name: str, *, token: str) -> dict[str, Any]:
        payload = force_paused_creation(
            {"name": name, "adset_id": adset_id, "creative": json.dumps({"creative_id": creative_id}), "status": "ACTIVE"},
            kind="ad",
        )
        payload["status"] = "PAUSED"
        result = self.mutate(
            "POST",
            f"{account_id}/ads",
            token=token,
            payload=payload,
            action="create_test_ad",
            adset_id=adset_id,
        )
        if result.get("shadow_mode"):
            raise PaidMediaError("shadow mode blocks Meta writes")
        created = result.get("result") if isinstance(result.get("result"), dict) else {}
        return created


def parse_insight_row(row: Mapping[str, Any]) -> dict[str, Any]:
    actions = _action_map(row.get("actions"))
    values = _action_map(row.get("action_values"))
    purchases = _first_action(actions, ("purchase", "offsite_conversion.fb_pixel_purchase", "cy_offerwall_paid", "omni_purchase"))
    purchase_value = _first_action(values, ("purchase", "offsite_conversion.fb_pixel_purchase", "cy_offerwall_paid", "omni_purchase"))
    subscribes = _first_action(actions, ("subscribe", "cy_rewarded_complete", "offsite_conversion.fb_pixel_subscribe"))
    subscribe_value = _first_action(values, ("subscribe", "cy_rewarded_complete", "offsite_conversion.fb_pixel_subscribe"))
    spend = _money(row.get("spend"))
    clicks = _money(row.get("clicks"))
    impressions = _money(row.get("impressions"))
    return {
        "account_id": str(row.get("account_id") or ""),
        "campaign_id": str(row.get("campaign_id") or ""),
        "adset_id": str(row.get("adset_id") or ""),
        "ad_id": str(row.get("ad_id") or ""),
        "spend": spend,
        "impressions": impressions,
        "clicks": clicks,
        "ctr": _money(row.get("ctr")) if row.get("ctr") not in (None, "") else ((clicks / impressions) * 100.0 if impressions else 0.0),
        "cpc": _money(row.get("cpc")),
        "cpm": _money(row.get("cpm")),
        "purchases": purchases,
        "purchase_value": purchase_value,
        "subscribes": subscribes,
        "subscribe_value": subscribe_value,
        "cpa": (spend / purchases) if purchases else 0.0,
        "actions": actions,
        "action_values": values,
    }


def _action_map(rows: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    if not isinstance(rows, list):
        return out
    for item in rows:
        if not isinstance(item, dict):
            continue
        key = str(item.get("action_type") or "").strip()
        if key:
            out[key] = _money(item.get("value"))
            out[key.casefold()] = out[key]
    return out


def _first_action(mapping: Mapping[str, float], names: Iterable[str]) -> float:
    lowered = {str(key).casefold(): float(value) for key, value in mapping.items()}
    for name in names:
        if name.casefold() in lowered:
            return float(lowered[name.casefold()])
        for key, value in lowered.items():
            if name.casefold() in key:
                return float(value)
    return 0.0


def _action_name(method: str, path: str, payload: Mapping[str, Any]) -> str:
    verb = method.upper()
    target = path.lower()
    status = str(payload.get("status") or "").upper()
    if verb == "DELETE":
        return "delete"
    if target.rstrip("/").endswith("/campaigns") and verb == "POST":
        return "create_campaign"
    if target.rstrip("/").endswith("/adsets") and verb == "POST":
        return "create_adset"
    if target.rstrip("/").endswith("/ads") and verb == "POST":
        return "create_ad"
    if status == "PAUSED":
        return "pause"
    if payload.get("daily_budget") is not None or payload.get("daily_budget_usd") is not None:
        return "adjust_budget"
    return "mutate"


def record_recommendation(
    home: Path | None,
    *,
    action: str,
    campaign_id: str = "",
    adset_id: str = "",
    reasoning: str = "",
    projected_impact: str = "",
    payload: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rec_id = f"pm-{int(time.time() * 1000)}-{os.urandom(3).hex()}"
    row = {
        "id": rec_id,
        "timestamp": utc_now(),
        "action": action,
        "campaign_id": campaign_id,
        "adset_id": adset_id,
        "reasoning": reasoning,
        "projected_impact": projected_impact,
        "meta_payload": dict(payload or {}),
        "comparison_status": "pending",
        "shadow_mode": True,
    }
    if extra:
        row.update(dict(extra))
    _append_jsonl(recommendations_path(home), redact_secrets(row, home))
    return row


def record_alert(home: Path | None, alert: Mapping[str, Any]) -> dict[str, Any]:
    row = {"timestamp": utc_now(), **dict(alert)}
    _append_jsonl(alerts_path(home), redact_secrets(row, home))
    return row


def _in_scope(cfg: Mapping[str, Any], *, account_id: str = "", campaign_id: str = "") -> bool:
    accounts = [str(item) for item in (cfg.get("shadow_ad_account_ids") or [])]
    campaigns = [str(item) for item in (cfg.get("shadow_campaign_ids") or [])]
    if not accounts and not campaigns:
        return True
    if campaign_id and campaigns and campaign_id in campaigns:
        return True
    if account_id and accounts and account_id in accounts:
        return True
    if campaigns and campaign_id and campaign_id not in campaigns:
        return False
    if accounts and account_id and account_id not in accounts:
        return False
    return not campaigns or bool(campaign_id and campaign_id in campaigns)


def collect_cycle(home: Path | None = None, *, opener: Opener | None = None, notify: bool = True) -> dict[str, Any]:
    ensure_runtime(home)
    cfg = load_config(home)
    client = MetaClient(home, opener=opener)
    previous = {}
    if insights_path(home).is_file():
        try:
            previous = json.loads(insights_path(home).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous = {}
    accounts_out: list[dict[str, Any]] = []
    insights: list[dict[str, Any]] = []
    campaigns: list[dict[str, Any]] = []
    errors: list[str] = []
    tokens = token_status(home)
    offline = not any(tokens.values())
    for account in cfg.get("accounts") or []:
        account_id = str(account.get("id") or "")
        token = _account_token(account, home)
        row = {
            "id": account_id,
            "bm": account.get("bm") or "",
            "currency": account.get("currency") or "USD",
            "token_configured": bool(token),
            "status": "missing_token" if not token else "ready",
            "campaigns": [],
        }
        if not token:
            accounts_out.append(row)
            continue
        if cfg.get("shadow_ad_account_ids") and account_id not in cfg.get("shadow_ad_account_ids") and not cfg.get("shadow_campaign_ids"):
            row["status"] = "out_of_scope"
            accounts_out.append(row)
            continue
        try:
            info = client.get_account(account_id, token)
            row["currency"] = str(info.get("currency") or row["currency"])
            row["name"] = str(info.get("name") or "")
            row["status"] = "connected"
            camps = client.get_campaigns(account_id, token)
            scoped = []
            for camp in camps:
                camp_id = str(camp.get("id") or "")
                if not _in_scope(cfg, account_id=account_id, campaign_id=camp_id):
                    continue
                scoped.append(camp)
                campaigns.append({**camp, "account_id": account_id, "currency": row["currency"]})
            row["campaigns"] = scoped
            for insight in client.get_insights(account_id, token):
                insight["account_id"] = insight.get("account_id") or account_id
                insight["currency"] = row["currency"]
                if _in_scope(cfg, account_id=account_id, campaign_id=str(insight.get("campaign_id") or "")):
                    insights.append(insight)
        except PaidMediaError as exc:
            row["status"] = "error"
            row["error"] = str(exc)
            errors.append(f"{account_id}: {exc}")
        accounts_out.append(row)
    snapshot = {
        "collected_at": utc_now(),
        "offline": offline,
        "accounts": accounts_out,
        "campaigns": campaigns,
        "insights": insights,
        "errors": errors,
    }
    _ensure_dir(data_dir(home))
    insights_path(home).write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    alerts, recs = evaluate_anomalies(home, snapshot, previous if isinstance(previous, dict) else {}, cfg)
    if notify:
        _maybe_telegram(home, alerts)
    return redact_secrets(
        {
            "ok": True,
            "offline": offline,
            "shadow_mode": bool(cfg.get("shadow_mode", True)),
            "accounts": accounts_out,
            "alerts": alerts,
            "recommendations": recs,
            "errors": errors,
            "token_status": tokens,
        },
        home,
    )


def evaluate_anomalies(
    home: Path | None,
    snapshot: Mapping[str, Any],
    previous: Mapping[str, Any],
    cfg: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    alerts: list[dict[str, Any]] = []
    recs: list[dict[str, Any]] = []
    prev_insights = {
        str(row.get("adset_id") or row.get("campaign_id") or row.get("account_id") or ""): row
        for row in (previous.get("insights") or [])
        if isinstance(row, dict)
    }
    spend_by_adset: dict[str, float] = {}
    gam = latest_gam(home)
    dre = dre_2_0(float(gam.get("gam_gross") or 0.0), _total_spend_usd(snapshot, cfg))
    if dre["meta_spend"] > 0 and dre["roi_pct"] < 0:
        alert = record_alert(home, {"kind": "negative_roi", "severity": "high", "detail": f"ROI {dre['roi_pct']:.1f}%", "dre": dre})
        alerts.append(alert)
    for camp in snapshot.get("campaigns") or []:
        if not isinstance(camp, dict):
            continue
        status = str(camp.get("effective_status") or camp.get("status") or "").upper()
        camp_id = str(camp.get("id") or "")
        related = [row for row in (snapshot.get("insights") or []) if isinstance(row, dict) and str(row.get("campaign_id") or "") == camp_id]
        impressions = sum(float(row.get("impressions") or 0) for row in related)
        if status == "ACTIVE" and impressions <= 0:
            alert = record_alert(home, {"kind": "zero_delivery", "severity": "medium", "campaign_id": camp_id, "detail": "Active campaign with zero delivery"})
            alerts.append(alert)
            recs.append(
                record_recommendation(
                    home,
                    action="pause",
                    campaign_id=camp_id,
                    reasoning="Active campaign delivered zero impressions.",
                    projected_impact="Stop wasted delivery once live writes are approved.",
                    payload={"method": "POST", "path": camp_id, "body": {"status": "PAUSED"}},
                )
            )
    cap = float(cfg.get("max_daily_budget_usd") or DEFAULT_MAX_DAILY_BUDGET_USD)
    cpa_cap = float(cfg.get("cpa_alert_usd") or 20.0)
    spike_mult = float(cfg.get("spend_spike_mult") or 2.0)
    ctr_drop = float(cfg.get("ctr_drop_pct") or 50.0)
    winner_roi = float(cfg.get("winner_roi_pct") or 30.0)
    for row in snapshot.get("insights") or []:
        if not isinstance(row, dict):
            continue
        adset_id = str(row.get("adset_id") or "")
        campaign_id = str(row.get("campaign_id") or "")
        spend = float(row.get("spend") or 0.0)
        spend_by_adset[adset_id or campaign_id] = spend
        prev = prev_insights.get(adset_id or campaign_id) or {}
        prev_spend = float(prev.get("spend") or 0.0)
        if spend > cap or (prev_spend > 0 and spend >= prev_spend * spike_mult):
            alert = record_alert(home, {"kind": "spend_spike", "severity": "high", "campaign_id": campaign_id, "adset_id": adset_id, "spend": spend})
            alerts.append(alert)
            recs.append(
                record_recommendation(
                    home,
                    action="pause",
                    campaign_id=campaign_id,
                    adset_id=adset_id,
                    reasoning=f"Spend spike detected at ${spend:.2f}.",
                    projected_impact="Pause the adset in shadow mode until the operator reviews it.",
                    payload={"method": "POST", "path": adset_id or campaign_id, "body": {"status": "PAUSED"}},
                )
            )
        cpa = float(row.get("cpa") or 0.0)
        purchases = float(row.get("purchases") or 0.0)
        if spend > 0 and (cpa > cpa_cap or (purchases <= 0 and spend >= cap * 0.5)):
            alert = record_alert(home, {"kind": "high_cpa", "severity": "high", "campaign_id": campaign_id, "adset_id": adset_id, "cpa": cpa, "spend": spend})
            alerts.append(alert)
            recs.append(
                record_recommendation(
                    home,
                    action="pause",
                    campaign_id=campaign_id,
                    adset_id=adset_id,
                    reasoning=f"High CPA or spend without purchases (CPA ${cpa:.2f}).",
                    projected_impact="Protect daily budget.",
                    payload={"method": "POST", "path": adset_id or campaign_id, "body": {"status": "PAUSED"}},
                )
            )
        prev_ctr = float(prev.get("ctr") or 0.0)
        ctr = float(row.get("ctr") or 0.0)
        if prev_ctr > 0 and ctr <= prev_ctr * (1.0 - ctr_drop / 100.0):
            alert = record_alert(home, {"kind": "ctr_drop", "severity": "medium", "campaign_id": campaign_id, "adset_id": adset_id, "ctr": ctr, "previous_ctr": prev_ctr})
            alerts.append(alert)
        purchase_value = float(row.get("purchase_value") or 0.0)
        if spend > 0 and purchase_value > 0:
            roi = ((purchase_value * WINUP_NET) - spend) / spend * 100.0
            if roi >= winner_roi:
                alert = record_alert(home, {"kind": "scaling_winner", "severity": "low", "campaign_id": campaign_id, "adset_id": adset_id, "roi_pct": roi})
                alerts.append(alert)
                recs.append(
                    record_recommendation(
                        home,
                        action="scale_winner",
                        campaign_id=campaign_id,
                        adset_id=adset_id,
                        reasoning=f"Winner ROI {roi:.1f}% is above {winner_roi:.0f}%.",
                        projected_impact="Propose a budget increase that still respects the daily cap.",
                        payload={"method": "POST", "path": adset_id or campaign_id, "body": {"daily_budget_usd": min(cap, max(spend * 1.2, spend + 1))}},
                    )
                )
    return alerts, recs


def _total_spend_usd(snapshot: Mapping[str, Any], cfg: Mapping[str, Any]) -> float:
    total = 0.0
    for row in snapshot.get("insights") or []:
        if not isinstance(row, dict):
            continue
        spend = float(row.get("spend") or 0.0)
        currency = str(row.get("currency") or "USD")
        if currency == "BRL" and float(cfg.get("brl_usd_rate") or 0) > 0:
            total += budget_to_usd(spend, currency, cfg)
        else:
            total += spend
    return total


def _maybe_telegram(home: Path | None, alerts: list[dict[str, Any]]) -> None:
    if not alerts:
        return
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() or (read_token("TELEGRAM_BOT_TOKEN", home) if home else "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if home is not None and not chat_id:
        chat_id = _read_env_file("TELEGRAM_CHAT_ID", Path(home) / ".env")
    if not token or not chat_id:
        return
    text = "Paid Media Expert alerts:\n" + "\n".join(
        f"- {row.get('kind')}: {row.get('detail') or row.get('campaign_id') or ''}" for row in alerts[:8]
    )
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:1500]}).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=15).read()
    except Exception:
        return


def panel_snapshot(home: Path | None = None) -> dict[str, Any]:
    ensure_runtime(home)
    cfg = load_config(home)
    gam = latest_gam(home)
    insights = {}
    if insights_path(home).is_file():
        try:
            insights = json.loads(insights_path(home).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            insights = {}
    spend = _total_spend_usd(insights if isinstance(insights, dict) else {}, cfg)
    dre = dre_2_0(float(gam.get("gam_gross") or 0.0), spend)
    dre["organic_excluded_usd"] = float(gam.get("organic_excluded_usd") or 0.0)
    tokens = token_status(home)
    accounts = []
    stored = {str(row.get("id")): row for row in (insights.get("accounts") or []) if isinstance(row, dict)} if isinstance(insights, dict) else {}
    for account in cfg.get("accounts") or []:
        account_id = str(account.get("id") or "")
        live = stored.get(account_id) or {}
        token_ok = bool(_account_token(account, home))
        accounts.append(
            {
                "id": account_id,
                "bm": account.get("bm") or "",
                "bm_id": account.get("bm_id") or "",
                "currency": live.get("currency") or account.get("currency") or "USD",
                "token_configured": token_ok,
                "status": live.get("status") or ("connected" if token_ok else "missing_token"),
                "name": live.get("name") or "",
            }
        )
    campaigns = []
    scoped_ids = set(cfg.get("shadow_campaign_ids") or [])
    for camp in (insights.get("campaigns") or []) if isinstance(insights, dict) else []:
        if not isinstance(camp, dict):
            continue
        camp_id = str(camp.get("id") or "")
        campaigns.append(
            {
                "id": camp_id,
                "name": camp.get("name") or camp_id,
                "status": camp.get("effective_status") or camp.get("status") or "",
                "account_id": camp.get("account_id") or "",
                "in_shadow_scope": camp_id in scoped_ids if scoped_ids else False,
                "daily_budget": camp.get("daily_budget") or "",
            }
        )
    isolated = bool(cfg.get("shadow_campaign_ids") or cfg.get("shadow_ad_account_ids"))
    view = {
        "agent": AGENT_ID,
        "shadow_mode": bool(cfg.get("shadow_mode", True)),
        "scope": "isolated_test" if isolated else "all_accounts",
        "scope_label": "Isolated Test Campaigns" if isolated else "All Accounts",
        "config": {
            "shadow_mode": bool(cfg.get("shadow_mode", True)),
            "shadow_campaign_ids": list(cfg.get("shadow_campaign_ids") or []),
            "shadow_ad_account_ids": list(cfg.get("shadow_ad_account_ids") or []),
            "max_daily_budget_usd": float(cfg.get("max_daily_budget_usd") or DEFAULT_MAX_DAILY_BUDGET_USD),
            "max_budget_increase_pct": float(cfg.get("max_budget_increase_pct") or DEFAULT_MAX_BUDGET_INCREASE_PCT),
            "paused_only_creation": True,
            "delete_disabled": True,
            "gam_sheet_id": cfg.get("gam_sheet_id") or DEFAULT_SHEET_ID,
            "brl_usd_rate": float(cfg.get("brl_usd_rate") or 0.0),
            "collect_interval_seconds": int(cfg.get("collect_interval_seconds") or 900),
        },
        "token_status": tokens,
        "meta_connected": any(tokens.values()),
        "offline": not any(tokens.values()),
        "accounts": accounts,
        "campaigns": campaigns,
        "dre": dre,
        "gam": {
            "gam_gross": float(gam.get("gam_gross") or 0.0),
            "organic_excluded_usd": float(gam.get("organic_excluded_usd") or 0.0),
            "source": gam.get("source") or "",
            "imported_at": gam.get("imported_at") or "",
        },
        "recommendations": list_recommendations(home),
        "alerts": list_alerts(home),
        "collected_at": insights.get("collected_at") if isinstance(insights, dict) else "",
    }
    return redact_secrets(view, home)


def chat_digest(home: Path | None = None) -> str:
    snap = panel_snapshot(home)
    dre = snap.get("dre") or {}
    recs = snap.get("recommendations") or []
    pending = [row for row in recs if row.get("comparison_status") == "pending"]
    lines = [
        "Paid Media Expert live context (deterministic, not model math):",
        f"SHADOW MODE: {'ON' if snap.get('shadow_mode') else 'OFF'}",
        f"Scope: {snap.get('scope_label')}",
        f"Meta connected: {'yes' if snap.get('meta_connected') else 'no — tokens missing or offline'}",
        (
            "DRE 2.0: "
            f"Meta Spend ${float(dre.get('meta_spend') or 0):.2f}, "
            f"GAM Gross ${float(dre.get('gam_gross') or 0):.2f}, "
            f"Net Revenue ${float(dre.get('net_revenue') or 0):.2f}, "
            f"Profit ${float(dre.get('profit') or 0):.2f}, "
            f"ROI {float(dre.get('roi_pct') or 0):.1f}%, "
            f"Diogo Share ${float(dre.get('diogo_share') or 0):.2f}, "
            f"Organic excluded ${float(dre.get('organic_excluded_usd') or 0):.2f}"
        ),
        f"Pending shadow recommendations: {len(pending)}",
        "Never request or repeat Meta tokens. Propose actions only; Shadow Mode records them and sends zero writes.",
    ]
    for row in pending[-5:]:
        lines.append(f"- {row.get('action')} {row.get('campaign_id') or row.get('adset_id')}: {row.get('reasoning')}")
    return "\n".join(lines)


def update_scope(home: Path | None, *, campaign_id: str = "", account_id: str = "", enabled: bool = True) -> dict[str, Any]:
    cfg = load_config(home)
    if campaign_id:
        ids = list(cfg.get("shadow_campaign_ids") or [])
        if enabled and campaign_id not in ids:
            ids.append(campaign_id)
        if not enabled:
            ids = [item for item in ids if item != campaign_id]
        cfg["shadow_campaign_ids"] = ids
    if account_id:
        ids = list(cfg.get("shadow_ad_account_ids") or [])
        if enabled and account_id not in ids:
            ids.append(account_id)
        if not enabled:
            ids = [item for item in ids if item != account_id]
        cfg["shadow_ad_account_ids"] = ids
    return save_config(home, cfg)


def start_collector(home: Path | None) -> None:
    global _COLLECTOR_STARTED
    if os.environ.get("HERMES_SWARM_TEST_GUARD") == "1":
        return
    if os.environ.get("HERDZ_PAID_MEDIA_COLLECTOR", "1").strip() in {"0", "false", "off"}:
        return
    with _COLLECTOR_LOCK:
        if _COLLECTOR_STARTED:
            return
        _COLLECTOR_STARTED = True

    def loop() -> None:
        while True:
            try:
                cfg = load_config(home)
                interval = max(60, int(cfg.get("collect_interval_seconds") or 900))
            except Exception:
                interval = 900
            time.sleep(interval)
            try:
                collect_cycle(home, notify=True)
            except Exception:
                continue

    threading.Thread(target=loop, name="paid-media-collector", daemon=True).start()


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VIDEO_SUFFIXES = {".mp4", ".webm", ".mov"}
CTA_CHOICES = {"LEARN_MORE", "SHOP_NOW", "SIGN_UP", "SUBSCRIBE", "WATCH_MORE", "APPLY_NOW", "CONTACT_US", "DOWNLOAD"}


def media_root(home: Path | None = None) -> Path:
    if home is not None:
        return Path(home) / "media"
    swarm_home = os.environ.get("HERMES_SWARM_HOME", "").strip()
    if swarm_home:
        return Path(swarm_home) / "media"
    return Path("/srv/hermes/media")


def resolve_creative(home: Path | None, relative: str) -> Path:
    raw = (relative or "").strip().lstrip("/")
    path = Path(raw)
    if not raw or path.is_absolute() or ".." in path.parts:
        raise PaidMediaError("creative path is not allowed")
    root = media_root(home).resolve()
    target = (root / path).resolve()
    if root not in target.parents and target != root:
        raise PaidMediaError("creative path is not allowed")
    if not target.is_file():
        raise PaidMediaError("creative file not found")
    if target.suffix.lower() not in IMAGE_SUFFIXES | VIDEO_SUFFIXES:
        raise PaidMediaError("creative must be an image or video")
    return target


def list_creative_library(home: Path | None = None, *, limit: int = 80) -> dict[str, Any]:
    root = media_root(home)
    rows: list[dict[str, Any]] = []
    if root.is_dir():
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix not in IMAGE_SUFFIXES | VIDEO_SUFFIXES:
                continue
            try:
                resolved = path.resolve()
                if root.resolve() not in resolved.parents:
                    continue
            except OSError:
                continue
            relative = resolved.relative_to(root.resolve()).as_posix()
            stat = resolved.stat()
            rows.append(
                {
                    "filename": resolved.name,
                    "path": relative,
                    "type": "video" if suffix in VIDEO_SUFFIXES else "image",
                    "size": int(stat.st_size),
                    "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "preview_url": f"/api/media/file?name={urllib.parse.quote(relative)}",
                }
            )
    rows.sort(key=lambda row: str(row.get("mtime") or ""), reverse=True)
    return {"creatives": rows[:limit], "root": "media"}


def _file_meta(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    suffix = path.suffix.lower()
    return {
        "filename": path.name,
        "path": path.name,
        "type": "video" if suffix in VIDEO_SUFFIXES else "image",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
    }


def _write_upload(home: Path | None, filename: str, payload: bytes) -> Path:
    folder = media_root(home) / "paid-media-uploads"
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(filename or "upload.bin").name).strip(".-") or "upload.bin"
    target = folder / f"{int(time.time())}-{safe}"
    target.write_bytes(payload)
    return target


def stage_creative_test(
    home: Path | None,
    body: Mapping[str, Any],
    *,
    opener: Opener | None = None,
) -> dict[str, Any]:
    ensure_runtime(home)
    cfg = load_config(home)
    account_id = str(body.get("account_id") or "").strip()
    adset_id = str(body.get("adset_id") or "").strip()
    page_id = str(body.get("page_id") or "").strip()
    name = str(body.get("name") or "HERDZ test ad").strip()[:120]
    primary_text = str(body.get("primary_text") or "").strip()
    headline = str(body.get("headline") or "").strip()
    destination_url = str(body.get("destination_url") or "").strip()
    cta = str(body.get("call_to_action") or "LEARN_MORE").strip().upper()
    if cta not in CTA_CHOICES:
        raise PaidMediaError("unsupported call to action")
    if not account_id or not adset_id or not page_id:
        raise PaidMediaError("account_id, adset_id, and page_id are required")
    media_path = str(body.get("media_path") or "").strip()
    upload_b64 = str(body.get("file_base64") or body.get("base64") or "").strip()
    upload_name = str(body.get("filename") or "upload.bin")
    if media_path:
        file_path = resolve_creative(home, media_path)
    elif upload_b64:
        try:
            raw = base64.b64decode(upload_b64, validate=False)
        except Exception as exc:
            raise PaidMediaError("creative upload is not valid base64") from exc
        if not raw:
            raise PaidMediaError("creative upload is empty")
        file_path = _write_upload(home, upload_name, raw)
    else:
        raise PaidMediaError("media_path or file upload is required")
    meta = _file_meta(file_path)
    try:
        meta["path"] = file_path.resolve().relative_to(media_root(home).resolve()).as_posix()
    except ValueError:
        meta["path"] = file_path.name
    upload_endpoint = "advideos" if meta["type"] == "video" else "adimages"
    upload_payload = {
        "method": "POST",
        "path": f"{account_id}/{upload_endpoint}",
        "body": {"filename": meta["filename"], "bytes_sha256": meta["sha256"], "size": meta["size"]},
    }
    creative_payload = {
        "method": "POST",
        "path": f"{account_id}/adcreatives",
        "body": {
            "name": name,
            "object_story_spec": {
                "page_id": page_id,
                "link_data": {
                    "message": primary_text,
                    "name": headline,
                    "link": destination_url,
                    "call_to_action": {"type": cta, "value": {"link": destination_url}},
                    "image_hash": "<from adimages>" if meta["type"] == "image" else "",
                    "video_id": "<from advideos>" if meta["type"] == "video" else "",
                },
            },
        },
    }
    ad_payload = force_paused_creation(
        {
            "name": name,
            "adset_id": adset_id,
            "creative": {"creative_id": "<from adcreatives>"},
            "status": str(body.get("status") or "PAUSED"),
        },
        kind="ad",
    )
    ad_payload["status"] = "PAUSED"
    payloads = {
        "upload": upload_payload,
        "adcreative": creative_payload,
        "ad": {"method": "POST", "path": f"{account_id}/ads", "body": {k: v for k, v in ad_payload.items() if k != "forced_paused"}},
    }
    client = MetaClient(home, opener=opener)
    if cfg.get("shadow_mode", True):
        rec = record_recommendation(
            home,
            action="stage_creative_test",
            campaign_id="",
            adset_id=adset_id,
            reasoning=f"Stage PAUSED test ad '{name}' from {meta['filename']}.",
            projected_impact="No Meta write while Shadow Mode is on.",
            payload=payloads,
            extra={"media": meta, "account_id": account_id, "page_id": page_id, "shadow_mode": True},
        )
        return redact_secrets({"ok": True, "sent": False, "shadow_mode": True, "recommendation": rec, "media": meta, "payloads": payloads}, home)
    token = ""
    for account in cfg.get("accounts") or []:
        if str(account.get("id") or "") == account_id:
            token = _account_token(account, home)
            break
    if not token:
        token = read_token("META_ACCESS_TOKEN", home)
    if not token:
        raise PaidMediaError("Meta token is missing")
    uploaded = client.upload_creative_file(account_id, file_path, token=token)
    creative_id = client.create_ad_creative(
        account_id,
        token=token,
        name=name,
        page_id=page_id,
        primary_text=primary_text,
        headline=headline,
        destination_url=destination_url,
        call_to_action=cta,
        image_hash=str(uploaded.get("hash") or ""),
        video_id=str(uploaded.get("id") or uploaded.get("video_id") or ""),
        media_type=str(meta["type"]),
    )
    ad = client.create_test_ad(account_id, adset_id, creative_id, name, token=token)
    rec = record_recommendation(
        home,
        action="stage_creative_test",
        adset_id=adset_id,
        reasoning=f"Created PAUSED test ad '{name}'.",
        projected_impact="Ad remains PAUSED.",
        payload=payloads,
        extra={"media": meta, "sent": True, "shadow_mode": False, "creative_id": creative_id, "ad": ad},
    )
    return redact_secrets({"ok": True, "sent": True, "shadow_mode": False, "recommendation": rec, "ad": ad, "creative_id": creative_id}, home)
