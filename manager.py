#!/usr/bin/env python3
"""Local Codex Account Manager & Auto-Rotator (stdlib only)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

ROOT_DIR = pathlib.Path(__file__).resolve().parent
ACCOUNTS_DIR = ROOT_DIR / "accounts"
CODEX_DIR = pathlib.Path.home() / ".codex"
ACTIVE_AUTH = CODEX_DIR / "auth.json"
BACKUP_AUTH = CODEX_DIR / "auth.json.bak"
TEMP_AUTH = CODEX_DIR / "auth.json.tmp"
CONFIG_FILE = ROOT_DIR / "pool-config.json"
USAGE_HISTORY_FILE = ROOT_DIR / "usage-history.json"
HTML_FILE = ROOT_DIR / "manager.html"

USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 47890
MAX_LOGS = 80

STATE_LOCK = threading.RLock()
QUOTA_CACHE: dict[str, dict[str, Any]] = {}
ACTIVITY_LOG: list[dict[str, Any]] = []
LAST_AUTO_CHECK_AT: str | None = None
LAST_AUTO_STATUS: str = "Chưa chạy"
WARMUP_LAST_RUN: dict[str, float] = {}
WARMUP_COOLDOWN_SECONDS = 20 * 60
SESSIONS_DIR = CODEX_DIR / "sessions"
TOKEN_STATS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
TOKEN_STATS_TTL_SECONDS = 30.0
USAGE_HISTORY_LOCK = threading.RLock()
MAX_HISTORY_EVENTS = 40
MAX_SWITCH_HISTORY = 500
ARCHIVED_SESSIONS_DIR = CODEX_DIR / "archived_sessions"


def load_usage_history() -> dict[str, Any]:
    with USAGE_HISTORY_LOCK:
        if USAGE_HISTORY_FILE.is_file():
            raw = load_json_file(USAGE_HISTORY_FILE)
            if isinstance(raw, dict) and isinstance(raw.get("accounts"), dict):
                if not isinstance(raw.get("switch_history"), list):
                    raw["switch_history"] = []
                return raw
        return {"accounts": {}, "switch_history": []}


def record_switch_event(account_name: str, ts: float | None = None) -> None:
    """Record when an account became active so token usage is attributed accurately across resumed chats."""
    if not account_name:
        return
    event_ts = float(ts if ts is not None else time.time())
    with USAGE_HISTORY_LOCK:
        hist = load_usage_history()
        sw = hist.setdefault("switch_history", [])
        if sw and isinstance(sw[-1], dict) and sw[-1].get("account") == account_name:
            return
        sw.append({"ts": event_ts, "account": account_name})
        sw.sort(key=lambda item: float(item.get("ts", 0.0)))
        if len(sw) > MAX_SWITCH_HISTORY:
            del sw[:-MAX_SWITCH_HISTORY]
        save_usage_history(hist)
    with STATE_LOCK:
        TOKEN_STATS_CACHE["ts"] = 0.0


def seed_initial_switch_event() -> None:
    """Ensure switch_history has at least one anchor point for the currently active account."""
    with USAGE_HISTORY_LOCK:
        hist = load_usage_history()
        if hist.get("switch_history"):
            return
    items, _, _ = get_sorted_accounts()
    active = next((a for a in items if a["is_active"]), None) or next(
        (a for a in items if a["same_account_id_as_active"]), None
    )
    if active:
        record_switch_event(active["name"], ts=time.time())


def resolve_account_at_timestamp(ts_val: float | None, switch_history: list[dict[str, Any]]) -> str | None:
    """Return the active account at ts_val based on switch_history, or None if ts_val predates history."""
    if ts_val is None or not switch_history:
        return None
    first_ts = float(switch_history[0].get("ts", 0.0))
    if ts_val < first_ts:
        return None
    chosen = switch_history[0].get("account")
    for item in switch_history:
        t = float(item.get("ts", 0.0))
        if t <= ts_val:
            chosen = item.get("account")
        else:
            break
    return str(chosen) if chosen else None


def save_usage_history(hist: dict[str, Any]) -> None:
    with USAGE_HISTORY_LOCK:
        tmp = USAGE_HISTORY_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(hist, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, USAGE_HISTORY_FILE)


def record_quota_snapshot(account_name: str, quota: dict[str, Any]) -> None:
    """Persist real consumption deltas (% used) and reset counts per account."""
    if not quota or quota.get("status") != "ok":
        return
    with USAGE_HISTORY_LOCK:
        hist = load_usage_history()
        accs = hist["accounts"]
        today = datetime.now().astimezone().strftime("%Y-%m-%d")
        rec = accs.get(account_name)
        if not isinstance(rec, dict):
            rec = {
                "last_updated": None,
                "windows": {},
                "today_date": today,
                "today_consumed_5h": 0.0,
                "today_consumed_long": 0.0,
                "today_resets_5h": 0,
                "today_resets_long": 0,
                "total_consumed_5h": 0.0,
                "total_consumed_long": 0.0,
                "total_resets_5h": 0,
                "total_resets_long": 0,
                "events": [],
            }
            accs[account_name] = rec

        if rec.get("today_date") != today:
            rec["today_date"] = today
            rec["today_consumed_5h"] = 0.0
            rec["today_consumed_long"] = 0.0
            rec["today_resets_5h"] = 0
            rec["today_resets_long"] = 0

        changed = False
        windows_state = rec.setdefault("windows", {})
        events = rec.setdefault("events", [])
        now_str = now_iso()

        for slot in ("primary", "secondary"):
            win = quota.get(slot)
            if not isinstance(win, dict):
                continue
            used = win.get("used_percent")
            if not isinstance(used, (int, float)):
                continue
            used_val = round(float(used), 2)
            reset_at = win.get("reset_at")
            label = classify_window_label(win) or slot
            is_short = is_5h_window(win)
            prev = windows_state.get(slot)

            if isinstance(prev, dict):
                prev_used = float(prev.get("used_percent", used_val))
                prev_reset = prev.get("reset_at")
                reset_happened = False
                # Detect reset when reset_at advances noticeably (> 60s) or used drops significantly (>= 10%)
                if isinstance(reset_at, (int, float)) and isinstance(prev_reset, (int, float)):
                    if (reset_at - prev_reset) > 60 and prev_used > 0:
                        reset_happened = True
                if not reset_happened and (prev_used - used_val) >= 10.0:
                    reset_happened = True

                if reset_happened:
                    if is_short:
                        rec["total_resets_5h"] = int(rec.get("total_resets_5h", 0)) + 1
                        rec["today_resets_5h"] = int(rec.get("today_resets_5h", 0)) + 1
                    else:
                        rec["total_resets_long"] = int(rec.get("total_resets_long", 0)) + 1
                        rec["today_resets_long"] = int(rec.get("today_resets_long", 0)) + 1
                    events.insert(0, {
                        "ts": now_str,
                        "window": label,
                        "type": "reset",
                        "from": prev_used,
                        "to": used_val,
                    })
                    changed = True

                    # If user already consumed some % right after reset, count it
                    if used_val > 0:
                        if is_short:
                            rec["total_consumed_5h"] = round(float(rec.get("total_consumed_5h", 0.0)) + used_val, 2)
                            rec["today_consumed_5h"] = round(float(rec.get("today_consumed_5h", 0.0)) + used_val, 2)
                        else:
                            rec["total_consumed_long"] = round(float(rec.get("total_consumed_long", 0.0)) + used_val, 2)
                            rec["today_consumed_long"] = round(float(rec.get("today_consumed_long", 0.0)) + used_val, 2)
                elif used_val > prev_used:
                    delta = round(used_val - prev_used, 2)
                    if is_short:
                        rec["total_consumed_5h"] = round(float(rec.get("total_consumed_5h", 0.0)) + delta, 2)
                        rec["today_consumed_5h"] = round(float(rec.get("today_consumed_5h", 0.0)) + delta, 2)
                    else:
                        rec["total_consumed_long"] = round(float(rec.get("total_consumed_long", 0.0)) + delta, 2)
                        rec["today_consumed_long"] = round(float(rec.get("today_consumed_long", 0.0)) + delta, 2)
                    if delta >= 1.0:
                        events.insert(0, {
                            "ts": now_str,
                            "window": label,
                            "type": "consume",
                            "delta": delta,
                            "from": prev_used,
                            "to": used_val,
                        })
                    changed = True

                if prev.get("used_percent") != used_val or prev.get("reset_at") != reset_at:
                    changed = True
            else:
                changed = True

            windows_state[slot] = {
                "label": label,
                "used_percent": used_val,
                "remaining_percent": round(max(0.0, min(100.0, 100.0 - used_val)), 2),
                "reset_at": reset_at,
                "limit_window_seconds": win.get("limit_window_seconds"),
            }

        if len(events) > MAX_HISTORY_EVENTS:
            del events[MAX_HISTORY_EVENTS:]

        if changed:
            rec["last_updated"] = now_str
            save_usage_history(hist)


def _load_thread_account_map() -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
    """Map account_id -> account_name, thread_id -> account_id, and aggregate SQLite tokens per account."""
    id_to_name: dict[str, str] = {}
    for name, auth_path in discover_account_dirs():
        m = parse_auth_metadata(auth_path)
        aid = m.get("account_id")
        if aid:
            id_to_name[str(aid)] = name

    thread_to_aid: dict[str, str] = {}
    db_totals: dict[str, dict[str, Any]] = {}
    state_db = CODEX_DIR / "state_5.sqlite"
    if state_db.is_file():
        import sqlite3
        conn = None
        try:
            conn = sqlite3.connect(f"file:{state_db.as_posix()}?mode=ro", uri=True, timeout=2.0)
            cur = conn.cursor()
            rows = cur.execute("SELECT id, creator_account_id, tokens_used FROM threads").fetchall()
            for tid, aid, toks in rows:
                aid_s = str(aid) if aid else ""
                if tid and aid_s:
                    thread_to_aid[str(tid)] = aid_s
                label = id_to_name.get(aid_s) if aid_s else None
                if not label:
                    continue
                b = db_totals.setdefault(label, {"threads": 0, "tokens_used": 0})
                b["threads"] += 1
                b["tokens_used"] += int(toks or 0)
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return id_to_name, thread_to_aid, db_totals

DEFAULT_CONFIG: dict[str, Any] = {
    "settings": {
        "auto_rotate": False,
        "threshold_percent": 5,
        "interval_seconds": 120,
        "strategy": "best_quota",  # best_quota | round_robin
        "auto_save_before_switch": True,
        "auto_refresh_token": False,
        "auto_check_quota": True,
        "auto_warmup": False,
        "warmup_prompt": "Reply with OK",
        "auto_restart_app": False,
        "auto_resume_cli": False,
        "continue_prompt": "Tiếp tục công việc đang dở ở bước vừa rồi.",
    },
    "accounts": {},
}

LAST_PENDING_SESSIONS: list[dict[str, Any]] = []
OAUTH_LOGIN_STATE: dict[str, Any] = {
    "status": "idle",  # idle | running | success | error | cancelled
    "message": "",
    "auth_url": None,
    "account_name": None,
    "started_at": None,
}
OAUTH_LOGIN_PROC: subprocess.Popen[str] | None = None


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def compute_local_token_stats(force: bool = False) -> dict[str, Any]:
    """Aggregate real token & prompt-cache stats from local ~/.codex/sessions/*.jsonl, split by account."""
    now = time.time()
    with STATE_LOCK:
        if (
            not force
            and TOKEN_STATS_CACHE["data"] is not None
            and (now - TOKEN_STATS_CACHE["ts"]) < TOKEN_STATS_TTL_SECONDS
        ):
            return TOKEN_STATS_CACHE["data"]

    def empty_bucket() -> dict[str, Any]:
        return {
            "requests": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
            "total_tokens": 0,
        }

    def finalize_bucket(b: dict[str, Any]) -> dict[str, Any]:
        inp = b["input_tokens"]
        b["cache_hit_percent"] = round((b["cached_input_tokens"] / inp) * 100.0, 1) if inp > 0 else None
        return b

    id_to_name, thread_to_aid, db_totals = _load_thread_account_map()
    import re as _re
    uuid_re = _re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", _re.IGNORECASE)

    today_prefix = datetime.now().astimezone().strftime("%Y-%m-%d")
    cutoff_7d = now - (7 * 86400)
    today_bucket = empty_bucket()
    week_bucket = empty_bucket()
    all_bucket = empty_bucket()
    by_model: dict[str, dict[str, Any]] = {}
    by_account: dict[str, dict[str, dict[str, Any]]] = {}
    scanned_files = 0

    def ensure_acc(acc_key: str) -> dict[str, dict[str, Any]]:
        if acc_key not in by_account:
            by_account[acc_key] = {
                "today": empty_bucket(),
                "week": empty_bucket(),
                "all": empty_bucket(),
            }
        return by_account[acc_key]

    seed_initial_switch_event()
    full_hist = load_usage_history()
    switch_history = sorted(
        [item for item in (full_hist.get("switch_history") or []) if isinstance(item, dict) and item.get("account")],
        key=lambda item: float(item.get("ts", 0.0)),
    )

    candidate_files: list[pathlib.Path] = []
    if SESSIONS_DIR.is_dir():
        candidate_files.extend(SESSIONS_DIR.rglob("*.jsonl"))
    if ARCHIVED_SESSIONS_DIR.is_dir():
        candidate_files.extend(ARCHIVED_SESSIONS_DIR.rglob("*.jsonl"))

    if candidate_files:
        files = sorted(candidate_files, key=lambda p: p.stat().st_mtime, reverse=True)
        for fp in files[:80]:
            scanned_files += 1
            file_matches = uuid_re.findall(fp.name)
            file_thread_id = file_matches[-1] if file_matches else ""
            try:
                with fp.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if '"token_usage_record"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if obj.get("type") != "token_usage_record":
                            continue
                        payload = obj.get("payload")
                        if not isinstance(payload, dict):
                            continue
                        usage = payload.get("usage")
                        if not isinstance(usage, dict):
                            continue

                        inp = int(usage.get("input_tokens") or 0)
                        cached = int(usage.get("cached_input_tokens") or 0)
                        cwrite = int(usage.get("cache_write_input_tokens") or 0)
                        out = int(usage.get("output_tokens") or 0)
                        reas = int(usage.get("reasoning_output_tokens") or 0)
                        tot = int(usage.get("total_tokens") or (inp + out))
                        model = str(payload.get("model") or "unknown")
                        ts_str = str(obj.get("timestamp") or "")
                        ts_float: float | None = None
                        is_today = False
                        is_7d = False
                        if ts_str:
                            try:
                                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone()
                                ts_float = dt.timestamp()
                                is_today = dt.strftime("%Y-%m-%d") == today_prefix
                                is_7d = ts_float >= cutoff_7d
                            except Exception:
                                pass

                        # Prefer timeline-based active account attribution (accurate even when resuming another account's chat)
                        acc_label = resolve_account_at_timestamp(ts_float, switch_history)
                        if not acc_label:
                            tid = str(payload.get("thread_id") or file_thread_id or "")
                            aid = thread_to_aid.get(tid, "")
                            acc_label = id_to_name.get(aid) if aid else None
                        if not acc_label:
                            acc_label = "Không rõ (tài khoản cũ)"

                        def add_to(b: dict[str, Any]) -> None:
                            b["requests"] += 1
                            b["input_tokens"] += inp
                            b["cached_input_tokens"] += cached
                            b["cache_write_input_tokens"] += cwrite
                            b["output_tokens"] += out
                            b["reasoning_output_tokens"] += reas
                            b["total_tokens"] += tot

                        add_to(all_bucket)
                        if is_7d:
                            add_to(week_bucket)
                        if is_today:
                            add_to(today_bucket)
                        if model not in by_model:
                            by_model[model] = empty_bucket()
                        add_to(by_model[model])

                        acc_buckets = ensure_acc(acc_label)
                        add_to(acc_buckets["all"])
                        if is_7d:
                            add_to(acc_buckets["week"])
                        if is_today:
                            add_to(acc_buckets["today"])
            except Exception:
                continue

    model_rows = [
        {"model": name, **finalize_bucket(b)}
        for name, b in by_model.items()
    ]
    model_rows.sort(key=lambda r: r["total_tokens"], reverse=True)

    # Ensure every known account appears in comparison list
    for name in id_to_name.values():
        ensure_acc(name)

    hist = load_usage_history().get("accounts", {})
    account_rows: list[dict[str, Any]] = []
    for name, buckets in by_account.items():
        h = hist.get(name) if isinstance(hist.get(name), dict) else {}
        dbt = db_totals.get(name) or {"threads": 0, "tokens_used": 0}
        account_rows.append({
            "account": name,
            "is_known": name in id_to_name.values(),
            "today": finalize_bucket(buckets["today"]),
            "week": finalize_bucket(buckets["week"]),
            "all": finalize_bucket(buckets["all"]),
            "db_threads": dbt["threads"],
            "db_tokens_used": dbt["tokens_used"],
            "history": {
                "last_updated": h.get("last_updated"),
                "today_consumed_5h": h.get("today_consumed_5h", 0.0),
                "today_consumed_long": h.get("today_consumed_long", 0.0),
                "today_resets_5h": h.get("today_resets_5h", 0),
                "today_resets_long": h.get("today_resets_long", 0),
                "total_consumed_5h": h.get("total_consumed_5h", 0.0),
                "total_consumed_long": h.get("total_consumed_long", 0.0),
                "total_resets_5h": h.get("total_resets_5h", 0),
                "total_resets_long": h.get("total_resets_long", 0),
                "recent_events": (h.get("events") or [])[:8],
            },
        })
    account_rows.sort(
        key=lambda r: (1 if r["is_known"] else 0, r["all"]["total_tokens"], r["db_tokens_used"]),
        reverse=True,
    )

    result = {
        "available": SESSIONS_DIR.is_dir(),
        "scanned_files": scanned_files,
        "updated_at": now_iso(),
        "today": finalize_bucket(today_bucket),
        "week": finalize_bucket(week_bucket),
        "all": finalize_bucket(all_bucket),
        "by_model": model_rows[:8],
        "by_account": account_rows,
    }
    with STATE_LOCK:
        TOKEN_STATS_CACHE["ts"] = now
        TOKEN_STATS_CACHE["data"] = result
    return result


def add_log(level: str, message: str) -> None:
    with STATE_LOCK:
        ACTIVITY_LOG.insert(0, {"time": now_iso(), "level": level, "message": message})
        if len(ACTIVITY_LOG) > MAX_LOGS:
            del ACTIVITY_LOG[MAX_LOGS:]


def sha256_file(path: pathlib.Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def load_json_file(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def decode_jwt_payload(token: str | None) -> dict[str, Any]:
    if not token or not isinstance(token, str):
        return {}
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    try:
        payload = parts[1].replace("-", "+").replace("_", "/")
        pad = (-len(payload)) % 4
        if pad:
            payload += "=" * pad
        raw = base64.b64decode(payload)
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def parse_auth_metadata(path: pathlib.Path) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "valid_json": False,
        "auth_mode": "unknown",
        "account_id": None,
        "email": None,
        "name": None,
        "plan_type": "unknown",
        "subscription_until": None,
        "token_exp": None,
        "token_expired": False,
        "last_refresh": None,
        "file_mtime": None,
        "file_size": 0,
        "sha256": None,
    }
    if not path.is_file():
        return meta

    stat = path.stat()
    meta["file_mtime"] = datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds")
    meta["file_size"] = stat.st_size
    meta["sha256"] = sha256_file(path)

    data = load_json_file(path)
    if data is None:
        return meta

    meta["valid_json"] = True
    meta["auth_mode"] = str(data.get("auth_mode") or "unknown")
    meta["last_refresh"] = data.get("last_refresh")

    tokens = data.get("tokens")
    if isinstance(tokens, dict):
        meta["account_id"] = tokens.get("account_id")
        id_claims = decode_jwt_payload(tokens.get("id_token"))
        access_claims = decode_jwt_payload(tokens.get("access_token"))

        auth_claim = id_claims.get("https://api.openai.com/auth")
        if not isinstance(auth_claim, dict):
            auth_claim = {}

        meta["email"] = id_claims.get("email") or access_claims.get("email")
        meta["name"] = id_claims.get("name")
        plan = auth_claim.get("chatgpt_plan_type")
        if plan:
            meta["plan_type"] = str(plan).lower()
        meta["subscription_until"] = auth_claim.get("chatgpt_subscription_active_until")
        if not meta["account_id"]:
            meta["account_id"] = auth_claim.get("chatgpt_account_id")

        exp = access_claims.get("exp") or id_claims.get("exp")
        if isinstance(exp, (int, float)):
            meta["token_exp"] = datetime.fromtimestamp(exp).astimezone().isoformat(timespec="seconds")
            meta["token_expired"] = exp < time.time()

    return meta


def load_config() -> dict[str, Any]:
    with STATE_LOCK:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if CONFIG_FILE.is_file():
            raw = load_json_file(CONFIG_FILE)
            if raw:
                if isinstance(raw.get("settings"), dict):
                    cfg["settings"].update(raw["settings"])
                if isinstance(raw.get("accounts"), dict):
                    cfg["accounts"] = raw["accounts"]
        return cfg


def save_config(cfg: dict[str, Any]) -> None:
    with STATE_LOCK:
        tmp = CONFIG_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)


def get_account_dir(name: str) -> pathlib.Path:
    """Resolve an account directory inside accounts/ first, falling back to ROOT_DIR for legacy layouts."""
    in_accounts = ACCOUNTS_DIR / name
    if in_accounts.is_dir():
        return in_accounts
    in_root = ROOT_DIR / name
    if in_root.is_dir():
        return in_root
    return in_accounts


def discover_account_dirs() -> list[tuple[str, pathlib.Path]]:
    result: list[tuple[str, pathlib.Path]] = []
    seen: set[str] = set()
    scan_roots = [ACCOUNTS_DIR, ROOT_DIR]
    for base in scan_roots:
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir():
                continue
            if entry.name.startswith(".") or entry.name in ("__pycache__", "accounts"):
                continue
            if entry.name in seen:
                continue
            auth_file = entry / "auth.json"
            if auth_file.is_file():
                result.append((entry.name, auth_file))
                seen.add(entry.name)
    result.sort(key=lambda item: item[0].lower())
    return result


TRASH_DIR = ROOT_DIR / ".trash"
INVALID_NAME_CHARS = set('<>:"/\\|?*')


def validate_account_name(name: str) -> tuple[bool, str]:
    clean = name.strip()
    if not clean:
        return False, "Tên tài khoản không được để trống."
    if len(clean) > 80:
        return False, "Tên tài khoản tối đa 80 ký tự."
    if clean in (".", "..") or clean.startswith(".") or clean.endswith("."):
        return False, "Tên tài khoản không được bắt đầu/kết thúc bằng dấu chấm."
    if any(ch in INVALID_NAME_CHARS for ch in clean):
        return False, 'Tên tài khoản không được chứa ký tự: < > : " / \\ | ? *'
    return True, clean


def parse_and_validate_auth_text(raw_text: str) -> tuple[dict[str, Any] | None, str]:
    try:
        data = json.loads(raw_text)
    except Exception as e:
        return None, f"Nội dung không phải JSON hợp lệ: {e}"
    if not isinstance(data, dict):
        return None, "auth.json phải là JSON object."
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        return None, "auth.json thiếu trường tokens.access_token."
    return data, ""


def add_account(
    name: str,
    auth_text: str | None = None,
    source: str = "json",
    note: str = "",
    enabled: bool = True,
) -> tuple[bool, str, str | None]:
    if source == "active":
        if not ACTIVE_AUTH.is_file():
            return False, "Không tìm thấy file .codex/auth.json đang đăng nhập.", None
        raw_text = ACTIVE_AUTH.read_text(encoding="utf-8")
    else:
        raw_text = auth_text or ""

    data, err = parse_and_validate_auth_text(raw_text)
    if data is None:
        return False, err, None

    tokens = data.get("tokens") or {}
    id_claims = decode_jwt_payload(tokens.get("id_token"))
    access_claims = decode_jwt_payload(tokens.get("access_token"))
    auth_claim = id_claims.get("https://api.openai.com/auth")
    if not isinstance(auth_claim, dict):
        auth_claim = {}
    email = id_claims.get("email") or access_claims.get("email")
    email_str = email.strip().lower() if isinstance(email, str) and email.strip() else ""
    new_account_id = tokens.get("account_id") or auth_claim.get("chatgpt_account_id")
    plan_type = str(auth_claim.get("chatgpt_plan_type") or "").strip().lower()

    # Check if exact same account_id already exists anywhere in the pool
    if new_account_id:
        for existing_name, existing_path in discover_account_dirs():
            em = parse_auth_metadata(existing_path)
            if em.get("account_id") == new_account_id:
                return False, f"Tài khoản này đã tồn tại trong thư mục '{existing_name}' (trùng account_id).", None

    # Always prefer email as folder name to avoid duplicates; fallback to provided name / timestamp
    if email_str:
        final_name = email_str
        if get_account_dir(final_name).exists():
            # Same email but different workspace/account_id (e.g. Plus vs Team)
            suffix = plan_type or str(new_account_id)[:8] or "alt"
            final_name = f"{email_str}__{suffix}"
    elif (name or "").strip():
        final_name = (name or "").strip()
    else:
        final_name = f"account-{int(time.time())}"

    ok, clean_or_err = validate_account_name(final_name)
    if not ok:
        return False, clean_or_err, None
    final_name = clean_or_err

    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    folder = ACCOUNTS_DIR / final_name
    if folder.exists() or (ROOT_DIR / final_name).exists():
        return False, f"Tài khoản '{final_name}' đã tồn tại.", None

    folder.mkdir(parents=True, exist_ok=False)
    auth_path = folder / "auth.json"
    tmp_path = folder / "auth.json.tmp"
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, auth_path)

    cfg = load_config()
    ensure_config_synced(cfg, [final_name])
    cfg["accounts"][final_name]["enabled"] = bool(enabled)
    cfg["accounts"][final_name]["note"] = str(note or "")[:200]
    save_config(cfg)

    add_log("success", f"Đã thêm tài khoản mới: '{final_name}'.")
    return True, f"Đã thêm tài khoản '{final_name}'.", final_name


def rename_account(old_name: str, new_name: str) -> tuple[bool, str]:
    old_name = old_name.strip()
    ok, clean_or_err = validate_account_name(new_name)
    if not ok:
        return False, clean_or_err
    new_name = clean_or_err

    if old_name == new_name:
        return True, "Tên mới trùng với tên cũ."

    old_dir = get_account_dir(old_name)
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    new_dir = ACCOUNTS_DIR / new_name
    if not old_dir.is_dir() or not (old_dir / "auth.json").is_file():
        return False, f"Không tìm thấy tài khoản '{old_name}'."
    if new_dir.exists() or (ROOT_DIR / new_name).exists():
        return False, f"Đã tồn tại thư mục tài khoản '{new_name}'."

    old_dir.rename(new_dir)
    cfg = load_config()
    if old_name in cfg["accounts"]:
        cfg["accounts"][new_name] = cfg["accounts"].pop(old_name)
    else:
        ensure_config_synced(cfg, [new_name])
    save_config(cfg)

    with STATE_LOCK:
        if old_name in QUOTA_CACHE:
            QUOTA_CACHE[new_name] = QUOTA_CACHE.pop(old_name)
        if old_name in WARMUP_LAST_RUN:
            WARMUP_LAST_RUN[new_name] = WARMUP_LAST_RUN.pop(old_name)

    add_log("info", f"Đã đổi tên tài khoản '{old_name}' → '{new_name}'.")
    return True, f"Đã đổi tên thành '{new_name}'."


def replace_account_auth(name: str, auth_text: str) -> tuple[bool, str]:
    target_dir = get_account_dir(name)
    auth_path = target_dir / "auth.json"
    if not target_dir.is_dir() or not auth_path.is_file():
        return False, f"Không tìm thấy tài khoản '{name}'."
    data, err = parse_and_validate_auth_text(auth_text)
    if data is None:
        return False, err

    bak_path = target_dir / "auth.json.bak"
    bak_path.write_bytes(auth_path.read_bytes())
    tmp_path = target_dir / "auth.json.tmp"
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, auth_path)

    with STATE_LOCK:
        QUOTA_CACHE.pop(name, None)
        WARMUP_LAST_RUN.pop(name, None)

    add_log("success", f"Đã cập nhật file auth.json mới cho '{name}'.")
    return True, f"Đã cập nhật auth.json cho '{name}'."


def start_oauth_login(name: str = "", note: str = "", enabled: bool = True) -> tuple[bool, str]:
    """Run `codex login` inside an isolated temp CODEX_HOME so active ~/.codex/auth.json is untouched."""
    global OAUTH_LOGIN_PROC
    codex_bin = find_codex_binary()
    if not codex_bin:
        return False, "Không tìm thấy lệnh codex.exe / codex.cmd trên máy. Hãy chạy Setup.bat để cài Codex CLI."

    with STATE_LOCK:
        if OAUTH_LOGIN_STATE.get("status") == "running":
            return False, "Đang có 1 phiên đăng nhập khác đang chờ. Hãy hoàn tất hoặc bấm Hủy."
        OAUTH_LOGIN_STATE.update({
            "status": "running",
            "message": "Đang khởi tạo đăng nhập ChatGPT (sẽ mở trình duyệt)...",
            "auth_url": None,
            "account_name": None,
            "started_at": now_iso(),
        })

    def worker() -> None:
        global OAUTH_LOGIN_PROC
        import re as _re
        url_re = _re.compile(r"https://[^\s\"'<>]+")
        tmp_dir = tempfile.mkdtemp(prefix="codex_oauth_login_")
        tmp_home = pathlib.Path(tmp_dir)
        try:
            env = os.environ.copy()
            env["CODEX_HOME"] = str(tmp_home)
            # Force file-backed auth.json in isolated temp CODEX_HOME
            (tmp_home / "config.toml").write_text('cli_auth_credentials_store = "file"\n', encoding="utf-8")

            proc = subprocess.Popen(
                [codex_bin, "login"],
                env=env,
                cwd=str(tmp_home),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with STATE_LOCK:
                OAUTH_LOGIN_PROC = proc

            if proc.stdout is not None:
                for line in proc.stdout:
                    clean = line.strip()
                    if not clean:
                        continue
                    m = url_re.search(clean)
                    if m:
                        url = m.group(0).rstrip(".,)")
                        with STATE_LOCK:
                            if OAUTH_LOGIN_STATE.get("status") == "running":
                                OAUTH_LOGIN_STATE["auth_url"] = url
                                OAUTH_LOGIN_STATE["message"] = "Đang chờ bạn hoàn tất đăng nhập trên trình duyệt..."

            rc = proc.wait()
            with STATE_LOCK:
                if OAUTH_LOGIN_STATE.get("status") == "cancelled":
                    return

            auth_file = tmp_home / "auth.json"
            if rc != 0 or not auth_file.is_file():
                with STATE_LOCK:
                    OAUTH_LOGIN_STATE.update({
                        "status": "error",
                        "message": f"Đăng nhập chưa hoàn tất hoặc bị lỗi (exit code {rc}).",
                    })
                return

            raw_auth = auth_file.read_text(encoding="utf-8")
            ok, msg, created = add_account(
                name=name,
                auth_text=raw_auth,
                source="json",
                note=note,
                enabled=enabled,
            )
            with STATE_LOCK:
                if ok and created:
                    OAUTH_LOGIN_STATE.update({
                        "status": "success",
                        "message": msg,
                        "account_name": created,
                    })
                else:
                    OAUTH_LOGIN_STATE.update({
                        "status": "error",
                        "message": msg,
                    })
        except Exception as e:
            with STATE_LOCK:
                if OAUTH_LOGIN_STATE.get("status") != "cancelled":
                    OAUTH_LOGIN_STATE.update({
                        "status": "error",
                        "message": f"{type(e).__name__}: {e}",
                    })
        finally:
            with STATE_LOCK:
                OAUTH_LOGIN_PROC = None
            shutil.rmtree(tmp_dir, ignore_errors=True)

    threading.Thread(target=worker, daemon=True).start()
    return True, "Đã bắt đầu đăng nhập ChatGPT."


def cancel_oauth_login() -> tuple[bool, str]:
    global OAUTH_LOGIN_PROC
    with STATE_LOCK:
        proc = OAUTH_LOGIN_PROC
        OAUTH_LOGIN_STATE.update({
            "status": "cancelled",
            "message": "Đã hủy phiên đăng nhập.",
            "auth_url": None,
        })
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    return True, "Đã hủy đăng nhập."


def delete_account(name: str) -> tuple[bool, str]:
    target_dir = get_account_dir(name)
    auth_path = target_dir / "auth.json"
    if not target_dir.is_dir() or not auth_path.is_file():
        return False, f"Không tìm thấy tài khoản '{name}'."

    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = TRASH_DIR / f"{name}-{stamp}"
    target_dir.rename(dest)

    cfg = load_config()
    cfg["accounts"].pop(name, None)
    save_config(cfg)

    with STATE_LOCK:
        QUOTA_CACHE.pop(name, None)
        WARMUP_LAST_RUN.pop(name, None)

    add_log("warn", f"Đã xóa tài khoản '{name}' (đã chuyển vào .trash).")
    return True, f"Đã xóa '{name}' (có thể khôi phục trong thư mục .trash)."


def get_startup_shortcut_path() -> pathlib.Path | None:
    if os.name != "nt":
        return None
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return pathlib.Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "CodexAccountManager.lnk"


def is_startup_enabled() -> bool:
    lnk = get_startup_shortcut_path()
    return bool(lnk and lnk.is_file())


def set_startup_enabled(enabled: bool) -> tuple[bool, str]:
    lnk = get_startup_shortcut_path()
    if lnk is None:
        return False, "Tính năng khởi động cùng Windows chỉ hỗ trợ trên Windows."

    if not enabled:
        try:
            if lnk.is_file():
                lnk.unlink()
            add_log("info", "Đã tắt khởi động cùng Windows.")
            return True, "Đã tắt khởi động cùng Windows."
        except Exception as e:
            return False, f"Không xóa được shortcut Startup: {e}"

    vbs_path = ROOT_DIR / "KhoiDongAn.vbs"
    if not vbs_path.is_file():
        return False, "Thiếu file KhoiDongAn.vbs trong thư mục."

    lnk.parent.mkdir(parents=True, exist_ok=True)
    ps_script = (
        "$sh = New-Object -ComObject WScript.Shell; "
        f"$s = $sh.CreateShortcut('{str(lnk).replace(chr(39), chr(39)*2)}'); "
        "$s.TargetPath = 'wscript.exe'; "
        f"$s.Arguments = '\"{str(vbs_path)}\" --no-browser'; "
        f"$s.WorkingDirectory = '{str(ROOT_DIR).replace(chr(39), chr(39)*2)}'; "
        "$s.Description = 'Codex Account Manager (chay an CMD)'; "
        "$s.Save()"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return False, f"Không tạo được shortcut Startup: {err[:180]}"
        add_log("success", "Đã bật khởi động cùng Windows (ẩn CMD).")
        return True, "Đã bật khởi động cùng Windows (chạy ẩn CMD)."
    except Exception as e:
        return False, f"Lỗi tạo shortcut Startup: {e}"


def ensure_config_synced(cfg: dict[str, Any], names: list[str]) -> bool:
    changed = False
    acc_cfg = cfg["accounts"]
    existing_orders = [
        v.get("order", 9999) for v in acc_cfg.values() if isinstance(v, dict) and isinstance(v.get("order"), int)
    ]
    next_order = (max(existing_orders) + 1) if existing_orders else 1
    for name in names:
        if name not in acc_cfg or not isinstance(acc_cfg[name], dict):
            acc_cfg[name] = {
                "enabled": True,
                "order": next_order,
                "note": "",
            }
            next_order += 1
            changed = True
        else:
            if "enabled" not in acc_cfg[name]:
                acc_cfg[name]["enabled"] = True
                changed = True
            if "order" not in acc_cfg[name] or not isinstance(acc_cfg[name]["order"], int):
                acc_cfg[name]["order"] = next_order
                next_order += 1
                changed = True
            if "note" not in acc_cfg[name]:
                acc_cfg[name]["note"] = ""
                changed = True
    return changed


def get_sorted_accounts() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    discovered = discover_account_dirs()
    names = [name for name, _ in discovered]
    cfg = load_config()
    if ensure_config_synced(cfg, names):
        save_config(cfg)

    active_meta = parse_auth_metadata(ACTIVE_AUTH)
    active_hash = active_meta.get("sha256")
    active_acc_id = active_meta.get("account_id")

    items: list[dict[str, Any]] = []
    with STATE_LOCK:
        for name, auth_path in discovered:
            meta = parse_auth_metadata(auth_path)
            c = cfg["accounts"].get(name, {})
            is_active = bool(active_hash and meta.get("sha256") == active_hash)
            same_account_id = bool(active_acc_id and meta.get("account_id") == active_acc_id)
            quota = QUOTA_CACHE.get(name, {
                "status": "unknown",
                "checked_at": None,
                "error": None,
            })
            items.append({
                "name": name,
                "enabled": bool(c.get("enabled", True)),
                "order": int(c.get("order", 9999)),
                "note": str(c.get("note", "")),
                "is_active": is_active,
                "same_account_id_as_active": same_account_id,
                "meta": meta,
                "quota": quota,
            })

    items.sort(key=lambda x: (x["order"], x["name"].lower()))
    return items, cfg, active_meta


def fetch_quota_for_file(auth_path: pathlib.Path) -> dict[str, Any]:
    checked_at = now_iso()
    data = load_json_file(auth_path)
    if data is None:
        return {
            "status": "error",
            "checked_at": checked_at,
            "error": "auth.json không hợp lệ hoặc rỗng",
        }
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        return {
            "status": "error",
            "checked_at": checked_at,
            "error": "Thiếu access_token trong auth.json",
        }

    headers = {
        "Authorization": f"Bearer {tokens['access_token']}",
        "User-Agent": "codex-cli",
        "originator": "Codex Desktop",
    }
    account_id = tokens.get("account_id")
    if account_id:
        headers["ChatGPT-Account-Id"] = str(account_id)

    req = urllib.request.Request(USAGE_URL, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        status = "expired" if e.code == 401 else "error"
        detail = f"HTTP {e.code} {e.reason}"
        if e.code == 401:
            detail = "HTTP 401 - Token hết hạn hoặc bị thu hồi"
        return {
            "status": status,
            "checked_at": checked_at,
            "http_status": e.code,
            "error": detail,
        }
    except Exception as e:
        return {
            "status": "error",
            "checked_at": checked_at,
            "error": f"{type(e).__name__}: {e}",
        }

    rl = payload.get("rate_limit") if isinstance(payload.get("rate_limit"), dict) else {}
    primary = rl.get("primary_window") if isinstance(rl.get("primary_window"), dict) else None
    secondary = rl.get("secondary_window") if isinstance(rl.get("secondary_window"), dict) else None
    credits = payload.get("credits") if isinstance(payload.get("credits"), dict) else None

    def normalize_win(win: dict[str, Any] | None) -> dict[str, Any] | None:
        if not win:
            return None
        used = win.get("used_percent")
        used_num = float(used) if isinstance(used, (int, float)) else None
        remaining = max(0.0, min(100.0, 100.0 - used_num)) if used_num is not None else None
        return {
            "used_percent": used_num,
            "remaining_percent": remaining,
            "limit_window_seconds": win.get("limit_window_seconds"),
            "reset_after_seconds": win.get("reset_after_seconds"),
            "reset_at": win.get("reset_at"),
        }

    plan_type = payload.get("plan_type")
    norm_primary = normalize_win(primary)
    norm_secondary = normalize_win(secondary)
    has_5h = is_5h_window(norm_primary) or is_5h_window(norm_secondary)
    warmup_win_label = None
    tmp_candidates = []
    for w in (norm_primary, norm_secondary):
        if isinstance(w, dict) and isinstance(w.get("limit_window_seconds"), (int, float)):
            lbl = classify_window_label(w)
            if lbl:
                tmp_candidates.append((float(w["limit_window_seconds"]), lbl))
    if tmp_candidates:
        tmp_candidates.sort(key=lambda item: item[0])
        warmup_win_label = tmp_candidates[0][1]
    return {
        "status": "ok",
        "checked_at": checked_at,
        "http_status": 200,
        "plan_type": str(plan_type).lower() if plan_type else None,
        "allowed": rl.get("allowed"),
        "limit_reached": rl.get("limit_reached"),
        "has_5h_window": has_5h,
        "warmup_window_label": warmup_win_label,
        "primary": norm_primary,
        "secondary": norm_secondary,
        "credits": {
            "has_credits": bool(credits.get("has_credits")) if credits else False,
            "unlimited": bool(credits.get("unlimited")) if credits else False,
            "balance": str(credits.get("balance", "0")) if credits else "0",
        } if credits else None,
        "error": None,
    }


def refresh_account_token(name: str) -> tuple[bool, str]:
    auth_path = get_account_dir(name) / "auth.json"
    if not auth_path.is_file():
        return False, f"Không tìm thấy thư mục tài khoản '{name}'."
    data = load_json_file(auth_path)
    if data is None:
        return False, f"auth.json của '{name}' không hợp lệ."
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return False, f"auth.json của '{name}' thiếu object tokens."
    refresh_token = tokens.get("refresh_token")
    prov = tokens.get("oauth_provenance") if isinstance(tokens.get("oauth_provenance"), dict) else {}
    issuer = (prov.get("issuer") or "").rstrip("/")
    client_id = prov.get("client_id")
    if not refresh_token or not issuer or not client_id:
        return False, "Thiếu refresh_token hoặc oauth_provenance (issuer/client_id) trong auth.json."

    token_url = f"{issuer}/oauth/token"
    payload = json.dumps({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }).encode("utf-8")
    req = urllib.request.Request(
        token_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "codex-cli",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        msg = f"HTTP {e.code} {e.reason}"
        try:
            err_body = json.loads(e.read().decode("utf-8"))
            err_code = err_body.get("error", {})
            if isinstance(err_code, dict) and err_code.get("message"):
                msg = f"HTTP {e.code}: {err_code['message']}"
            elif isinstance(err_code, str):
                msg = f"HTTP {e.code}: {err_code}"
        except Exception:
            pass
        add_log("warn", f"Refresh token thất bại cho '{name}': {msg}")
        return False, msg
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        add_log("warn", f"Refresh token lỗi cho '{name}': {msg}")
        return False, msg

    new_access = result.get("access_token")
    if not new_access or not isinstance(new_access, str):
        return False, "Phản hồi OAuth không chứa access_token mới."

    # Backup original file before overwriting
    bak_path = auth_path.with_suffix(".json.bak")
    if not bak_path.exists():
        bak_path.write_bytes(auth_path.read_bytes())

    tokens["access_token"] = new_access
    if isinstance(result.get("id_token"), str) and result["id_token"]:
        tokens["id_token"] = result["id_token"]
    if isinstance(result.get("refresh_token"), str) and result["refresh_token"]:
        tokens["refresh_token"] = result["refresh_token"]
    data["last_refresh"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    tmp = auth_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, auth_path)

    # Clear cached quota error so next check is fresh
    with STATE_LOCK:
        QUOTA_CACHE.pop(name, None)

    add_log("success", f"Đã refresh token thành công cho '{name}'.")
    return True, f"Đã làm mới token cho '{name}'."


def check_account_quota(name: str) -> dict[str, Any]:
    auth_path = get_account_dir(name) / "auth.json"
    if not auth_path.is_file():
        return {"status": "error", "checked_at": now_iso(), "error": "Không tìm thấy thư mục tài khoản"}
    res = fetch_quota_for_file(auth_path)
    if res.get("status") == "expired":
        cfg = load_config()
        if cfg["settings"].get("auto_refresh_token", False):
            ok, _ = refresh_account_token(name)
            if ok:
                res = fetch_quota_for_file(auth_path)
    if res.get("status") == "ok":
        record_quota_snapshot(name, res)
    with STATE_LOCK:
        QUOTA_CACHE[name] = res
    return res


def check_all_quotas() -> dict[str, dict[str, Any]]:
    discovered = discover_account_dirs()
    results: dict[str, dict[str, Any]] = {}
    for name, _ in discovered:
        results[name] = check_account_quota(name)
    add_log("info", f"Đã kiểm tra quota cho {len(results)} tài khoản.")
    return results


def quota_is_low(quota: dict[str, Any], threshold: float) -> tuple[bool, str]:
    status = quota.get("status")
    if status == "expired":
        return True, "token hết hạn (401)"
    if status != "ok":
        return False, "unknown"
    if quota.get("limit_reached") is True or quota.get("allowed") is False:
        return True, "đã chạm giới hạn quota"
    primary = quota.get("primary") or {}
    secondary = quota.get("secondary") or {}
    p_rem = primary.get("remaining_percent")
    s_rem = secondary.get("remaining_percent")
    if isinstance(p_rem, (int, float)) and p_rem <= threshold:
        return True, f"quota 5h còn {p_rem:.0f}% (<= {threshold:.0f}%)"
    if isinstance(s_rem, (int, float)) and s_rem <= threshold:
        return True, f"quota tuần còn {s_rem:.0f}% (<= {threshold:.0f}%)"
    return False, "ok"


def save_active_to_account(name: str, force: bool = False) -> tuple[bool, str]:
    target_path = get_account_dir(name) / "auth.json"
    if not target_path.is_file():
        return False, f"Không tìm thấy thư mục tài khoản '{name}'."
    active_meta = parse_auth_metadata(ACTIVE_AUTH)
    if not active_meta["valid_json"]:
        return False, "auth.json đang dùng ở .codex không tồn tại hoặc không hợp lệ."
    target_meta = parse_auth_metadata(target_path)
    if not force:
        if not active_meta["account_id"] or not target_meta["account_id"]:
            return False, "Không thể xác minh account_id để tránh ghi đè nhầm."
        if active_meta["account_id"] != target_meta["account_id"]:
            return False, "account_id của .codex không khớp với thư mục này."

    src_hash = sha256_file(ACTIVE_AUTH)
    if src_hash == target_meta.get("sha256"):
        return True, f"auth.json của '{name}' đã khớp với .codex (không cần ghi lại)."

    tmp = target_path.with_suffix(".json.tmp")
    tmp.write_bytes(ACTIVE_AUTH.read_bytes())
    os.replace(tmp, target_path)
    if sha256_file(target_path) != src_hash:
        return False, "Xác minh SHA-256 sau khi lưu thất bại."
    add_log("info", f"Đã lưu ngược token mới từ .codex vào '{name}'.")
    return True, f"Đã cập nhật auth.json cho '{name}'."


def _clean_win_path(p: str | None) -> str | None:
    if not p:
        return None
    s = str(p).strip()
    if s.startswith("\\\\?\\"):
        s = s[4:]
    return s or None


def _short_title(text: str | None, max_len: int = 90) -> str | None:
    if not text:
        return None
    s = " ".join(str(text).replace("\r", " ").replace("\n", " ").split()).strip()
    if not s:
        return None
    return s[:max_len] + ("…" if len(s) > max_len else "")


def load_thread_metadata_map() -> dict[str, dict[str, str | None]]:
    """Read chat title & project name from local ~/.codex/state_5.sqlite and session_index.jsonl."""
    meta: dict[str, dict[str, str | None]] = {}

    # 1. session_index.jsonl (has nice display thread_name)
    idx_file = CODEX_DIR / "session_index.jsonl"
    if idx_file.is_file():
        try:
            with idx_file.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    tid = obj.get("id")
                    tname = _short_title(obj.get("thread_name"))
                    if tid and tname:
                        meta[str(tid)] = {"title": tname, "project": None, "cwd": None}
        except Exception:
            pass

    # 2. state_5.sqlite (join threads -> projects for exact project name + cwd fallback)
    state_db = CODEX_DIR / "state_5.sqlite"
    if state_db.is_file():
        import sqlite3
        conn = None
        try:
            conn = sqlite3.connect(f"file:{state_db.as_posix()}?mode=ro", uri=True, timeout=2.0)
            cur = conn.cursor()
            rows = cur.execute(
                """
                SELECT t.id, t.name, t.title, t.cwd, p.name, t.archived
                FROM threads t
                LEFT JOIN projects p ON t.project_id = p.id
                """
            ).fetchall()
            for tid, t_name, t_title, t_cwd, p_name, t_archived in rows:
                if not tid:
                    continue
                tid_s = str(tid)
                clean_cwd = _clean_win_path(t_cwd)
                project_name = str(p_name).strip() if p_name else None
                if not project_name and clean_cwd:
                    project_name = pathlib.PureWindowsPath(clean_cwd).name or pathlib.PurePosixPath(clean_cwd).name or None
                existing = meta.get(tid_s, {"title": None, "project": None, "cwd": None, "archived": False})
                best_title = existing.get("title") or _short_title(t_name) or _short_title(t_title)
                meta[tid_s] = {
                    "title": best_title,
                    "project": project_name,
                    "cwd": clean_cwd,
                    "archived": bool(t_archived),
                }
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return meta


def scan_unfinished_sessions(limit_files: int = 16) -> list[dict[str, Any]]:
    """Inspect recent ~/.codex/sessions/*.jsonl accurately to distinguish unfinished vs completed chats."""
    if not SESSIONS_DIR.is_dir():
        return []
    files = sorted(SESSIONS_DIR.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    meta_map = load_thread_metadata_map()
    import re as _re
    uuid_re = _re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", _re.IGNORECASE)

    # First pass: parse lifecycle state for recent rollout files
    parsed: list[dict[str, Any]] = []
    completed_parents: set[str] = set()
    limit_re = _re.compile(r"(usage limit|rate limit|quota|429|limit reached|out of credits)", _re.IGNORECASE)

    for fp in files[:limit_files]:
        last_state = None
        last_reason = None
        last_ts = None
        last_is_limit = False
        last_agent_msg_empty = False
        last_rate_exhausted = False
        try:
            with fp.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"event_msg"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    ts = obj.get("timestamp")
                    if ts:
                        last_ts = str(ts)
                    p = obj.get("payload")
                    if not isinstance(p, dict):
                        continue
                    pt = p.get("type")
                    if pt == "token_count":
                        rl = p.get("rate_limits")
                        if isinstance(rl, dict):
                            prim = rl.get("primary") or {}
                            sec = rl.get("secondary") or {}
                            p_used = prim.get("used_percent") if isinstance(prim, dict) else None
                            s_used = sec.get("used_percent") if isinstance(sec, dict) else None
                            last_rate_exhausted = bool(
                                (isinstance(p_used, (int, float)) and p_used >= 100)
                                or (isinstance(s_used, (int, float)) and s_used >= 100)
                            )
                    elif pt in ("task_started", "turn_started", "task_complete", "turn_completed", "turn_aborted", "error"):
                        last_state = str(pt)
                        if pt == "task_complete":
                            lam = p.get("last_agent_message")
                            last_agent_msg_empty = (lam is None) or (str(lam).strip() == "")
                            if last_agent_msg_empty and last_rate_exhausted:
                                last_is_limit = True
                                last_reason = "usage limit"
                            else:
                                last_is_limit = False
                                last_reason = None
                        else:
                            last_agent_msg_empty = False
                            msg_txt = str(p.get("reason") or p.get("message") or p.get("error") or "")
                            last_reason = msg_txt[:120] if msg_txt else None
                            last_is_limit = bool(msg_txt and limit_re.search(msg_txt))
        except Exception:
            continue

        matches = uuid_re.findall(fp.name)
        thread_id = matches[-1] if matches else None
        parent_ids = matches[:-1] if len(matches) > 1 else []
        is_truly_complete = last_state in ("task_complete", "turn_completed") and not last_agent_msg_empty
        if is_truly_complete:
            for pid in parent_ids:
                completed_parents.add(pid.lower())
        parsed.append({
            "fp": fp,
            "thread_id": thread_id,
            "last_state": last_state,
            "last_reason": last_reason,
            "last_is_limit": last_is_limit,
            "last_agent_msg_empty": last_agent_msg_empty,
            "last_ts": last_ts,
        })

    unfinished: list[dict[str, Any]] = []
    for entry in parsed:
        last_state = entry["last_state"]
        incomplete_empty_complete = (
            last_state == "task_complete" and bool(entry.get("last_agent_msg_empty"))
        )
        if last_state not in ("task_started", "turn_started", "turn_aborted", "error") and not incomplete_empty_complete:
            continue
        fp = entry["fp"]
        thread_id = entry["thread_id"]
        # Skip if a forked/resumed child rollout already completed this parent thread
        if thread_id and thread_id.lower() in completed_parents:
            continue
        # Only consider sessions updated in the last 6 hours
        age_s = time.time() - fp.stat().st_mtime
        if age_s > 6 * 3600:
            continue
        t_meta = meta_map.get(thread_id or "", {})
        if t_meta.get("archived"):
            continue

        if entry["last_is_limit"]:
            state_label = "hết usage / rate limit"
        elif incomplete_empty_complete:
            state_label = "bị ngắt (chưa có phản hồi cuối)"
        elif last_state == "turn_aborted":
            state_label = f"bị dừng ({entry['last_reason']})" if entry["last_reason"] else "bị dừng"
        elif last_state == "error":
            state_label = "lỗi"
        else:
            state_label = "đang chạy dở"

        unfinished.append({
            "file": fp.name,
            "thread_id": thread_id,
            "title": t_meta.get("title") or thread_id or fp.name,
            "project": t_meta.get("project"),
            "cwd": t_meta.get("cwd"),
            "last_state": last_state,
            "state_label": state_label,
            "last_ts": entry["last_ts"],
            "age_minutes": max(0, int(age_s // 60)),
        })
    return unfinished


def find_codex_binary() -> str | None:
    """Locate codex binary even when launched via pythonw.exe / Startup with a minimal PATH."""
    found = shutil.which("codex")
    if found:
        return found
    if os.name == "nt":
        # 1. Prefer bundled desktop codex.exe (runs directly without cmd.exe wrapper)
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            bin_root = pathlib.Path(local_appdata) / "OpenAI" / "Codex" / "bin"
            if bin_root.is_dir():
                exes = sorted(
                    bin_root.rglob("codex.exe"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if exes:
                    return str(exes[0])
        # 2. Global npm install
        appdata = os.environ.get("APPDATA")
        if appdata:
            npm_cmd = pathlib.Path(appdata) / "npm" / "codex.cmd"
            if npm_cmd.is_file():
                return str(npm_cmd)
    return None


def trigger_cli_resume_background(thread_id: str, prompt: str, cwd: str | None = None) -> tuple[bool, str]:
    codex_bin = find_codex_binary()
    if not codex_bin:
        msg = "Không tìm thấy codex.exe hoặc codex.cmd trên máy."
        add_log("warn", msg)
        return False, msg
    if not thread_id:
        return False, "Thiếu thread_id."

    work_dir = cwd if (cwd and pathlib.Path(cwd).is_dir()) else str(ROOT_DIR)
    cmd = [codex_bin, "exec", "resume", "--all", "--skip-git-repo-check", thread_id, prompt]
    log_file = ROOT_DIR / "resume-last.log"
    try:
        fh = log_file.open("a", encoding="utf-8", errors="replace")
        fh.write(f"\n=== [{now_iso()}] Resume {thread_id} (cwd={work_dir}) ===\n")
        fh.write(f"CMD: {' '.join(cmd)}\n")
        fh.flush()
        flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            cmd,
            cwd=work_dir,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=False,
        )
        add_log("success", f"Đã gửi lệnh tiếp tục (CLI) cho phiên {thread_id} (log: resume-last.log).")
        return True, f"Đã khởi chạy tiếp tục (CLI) cho phiên {thread_id}."
    except Exception as e:
        add_log("warn", f"Không chạy được resume CLI cho {thread_id}: {e}")
        return False, f"{type(e).__name__}: {e}"


def restart_chatgpt_app(auto_resume_cli: bool | None = None) -> tuple[bool, str, list[dict[str, Any]]]:
    """Check unfinished chats, restart ChatGPT/Codex desktop app, and optionally resume via CLI."""
    global LAST_PENDING_SESSIONS
    if os.name != "nt":
        return False, "Khởi động lại ChatGPT app hiện chỉ hỗ trợ trên Windows.", []

    cfg = load_config()
    do_resume = bool(cfg["settings"].get("auto_resume_cli", False)) if auto_resume_cli is None else bool(auto_resume_cli)
    prompt = str(cfg["settings"].get("continue_prompt") or "Tiếp tục công việc đang dở ở bước vừa rồi.").strip()

    # 1. Inspect unfinished sessions BEFORE stopping the app
    pending = scan_unfinished_sessions()
    with STATE_LOCK:
        LAST_PENDING_SESSIONS = pending
    if pending:
        add_log("warn", f"Phát hiện {len(pending)} đoạn chat đang dở trước khi tắt ChatGPT app.")
    else:
        add_log("info", "Không có đoạn chat nào đang dở trước khi tắt ChatGPT app.")

    # 2. Stop running ChatGPT app processes and relaunch via StartApps (portable across app versions/PCs)
    ps_cmd = (
        "$app = Get-StartApps | Where-Object { $_.Name -match '^(ChatGPT|Codex)$' } | Select-Object -First 1; "
        "Stop-Process -Name 'ChatGPT' -Force -ErrorAction SilentlyContinue; "
        "Start-Sleep -Seconds 2; "
        "if ($app) { Start-Process 'explorer.exe' -ArgumentList ('shell:AppsFolder\\' + $app.AppID) } "
        "else { throw 'Khong tim thay ung dung ChatGPT/Codex trong Start Menu.' }; "
        "Start-Sleep -Seconds 4; "
        "$cnt = (Get-Process -Name 'ChatGPT' -ErrorAction SilentlyContinue | Measure-Object).Count; "
        "Write-Output ('RELAUNCHED:' + $cnt)"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            add_log("error", f"Restart ChatGPT app lỗi: {err[:180]}")
            return False, f"Restart lỗi: {err[:180]}", pending
    except Exception as e:
        add_log("error", f"Restart ChatGPT app lỗi: {e}")
        return False, f"{type(e).__name__}: {e}", pending

    add_log("success", "Đã khởi động lại ChatGPT app để nhận tài khoản mới.")

    # 3. Optionally trigger CLI resume for unfinished threads after app is up
    resumed_count = 0
    resume_errors: list[str] = []
    if do_resume and pending:
        for item in pending:
            tid = item.get("thread_id")
            if tid:
                ok_r, msg_r = trigger_cli_resume_background(tid, prompt, cwd=item.get("cwd"))
                if ok_r:
                    resumed_count += 1
                else:
                    resume_errors.append(msg_r)

    msg = "Đã khởi động lại ChatGPT app."
    if pending:
        msg += f" Phát hiện {len(pending)} task đang dở"
        if do_resume:
            msg += f" (đã gửi lệnh tiếp tục CLI cho {resumed_count}/{len(pending)} phiên)."
            if resume_errors:
                msg += f" Lỗi: {resume_errors[0]}"
        else:
            msg += " (đã lưu danh sách ở đầu trang để bạn tiếp tục)."
    return True, msg, pending


def switch_to_account(name: str, reason: str = "thủ công") -> tuple[bool, str]:
    target_path = get_account_dir(name) / "auth.json"
    if not target_path.is_file():
        return False, f"Không tìm thấy tài khoản '{name}'."
    target_meta = parse_auth_metadata(target_path)
    if not target_meta["valid_json"]:
        return False, f"auth.json của '{name}' không hợp lệ hoặc rỗng."

    cfg = load_config()
    if cfg["settings"].get("auto_save_before_switch", True) and ACTIVE_AUTH.is_file():
        active_meta = parse_auth_metadata(ACTIVE_AUTH)
        active_hash = active_meta.get("sha256")
        active_acc_id = active_meta.get("account_id")
        if active_meta["valid_json"] and active_acc_id:
            for existing_name, existing_path in discover_account_dirs():
                if existing_name == name:
                    continue
                em = parse_auth_metadata(existing_path)
                if em.get("account_id") == active_acc_id and em.get("sha256") != active_hash:
                    # Only auto-save if active file is newer or has newer last_refresh
                    active_ref = active_meta.get("last_refresh") or ""
                    existing_ref = em.get("last_refresh") or ""
                    if active_ref > existing_ref:
                        ok, msg = save_active_to_account(existing_name, force=False)
                        if not ok:
                            add_log("warn", f"Không tự lưu được token cũ cho '{existing_name}': {msg}")
                    break

    CODEX_DIR.mkdir(parents=True, exist_ok=True)
    if ACTIVE_AUTH.is_file():
        BACKUP_AUTH.write_bytes(ACTIVE_AUTH.read_bytes())

    target_bytes = target_path.read_bytes()
    expected_hash = hashlib.sha256(target_bytes).hexdigest().upper()
    TEMP_AUTH.write_bytes(target_bytes)
    if sha256_file(TEMP_AUTH) != expected_hash:
        TEMP_AUTH.unlink(missing_ok=True)
        return False, "Hash file tạm không khớp."
    os.replace(TEMP_AUTH, ACTIVE_AUTH)
    if sha256_file(ACTIVE_AUTH) != expected_hash:
        return False, "Xác minh SHA-256 sau khi chuyển thất bại."

    record_switch_event(name)
    add_log("success", f"Đã chuyển sang '{name}' ({reason}).")
    msg = f"Đã chuyển sang tài khoản '{name}'."
    if cfg["settings"].get("auto_restart_app", False):
        r_ok, r_msg, _ = restart_chatgpt_app()
        msg += f" {r_msg}" if r_ok else f" (Restart app lỗi: {r_msg})"
    return True, msg


def get_next_reset_wait_seconds(items: list[dict[str, Any]] | None = None) -> tuple[int | None, str | None, str | None]:
    """Find the shortest reset countdown among enabled accounts so caller can wait and reuse."""
    if items is None:
        items, cfg, _ = get_sorted_accounts()
    else:
        cfg = load_config()
    threshold = float(cfg["settings"].get("threshold_percent", 5))
    best: tuple[float, str, str] | None = None

    for acc in items:
        if not acc.get("enabled"):
            continue
        q = acc.get("quota") or {}
        if q.get("status") != "ok":
            continue
        # Inspect whichever windows are exhausted / at or below threshold
        blocking_waits: list[tuple[float, str]] = []
        for key in ("primary", "secondary"):
            win = q.get(key)
            if not isinstance(win, dict):
                continue
            reset_s = win.get("reset_after_seconds")
            rem = win.get("remaining_percent")
            if not isinstance(reset_s, (int, float)) or reset_s <= 0:
                continue
            is_exhausted = (
                (isinstance(rem, (int, float)) and rem <= threshold)
                or (rem is None and (q.get("limit_reached") is True or q.get("allowed") is False))
            )
            if is_exhausted:
                lbl = classify_window_label(win) or key
                blocking_waits.append((float(reset_s), lbl))
        if not blocking_waits:
            continue
        # An account is usable again once its LONGEST blocking window resets
        account_wait, account_lbl = max(blocking_waits, key=lambda x: x[0])
        if best is None or account_wait < best[0]:
            best = (account_wait, acc["name"], account_lbl)

    if best is None:
        return None, None, None
    # Add small buffer so backend has fully reset before retrying
    return max(15, int(best[0]) + 15), best[1], best[2]


def choose_next_account(check_fresh: bool = True, allow_current_if_viable: bool = False) -> tuple[dict[str, Any] | None, str]:
    items, cfg, _ = get_sorted_accounts()
    threshold = float(cfg["settings"].get("threshold_percent", 5))
    strategy = cfg["settings"].get("strategy", "best_quota")

    pool = [acc for acc in items if acc["enabled"]]
    if not pool:
        return None, "Không có tài khoản nào đang bật trong list xoay."

    active_idx = -1
    for i, acc in enumerate(pool):
        if acc["is_active"] or acc["same_account_id_as_active"]:
            active_idx = i
            break

    candidates = list(pool) if allow_current_if_viable else [
        acc for acc in pool if not (acc["is_active"] or acc["same_account_id_as_active"])
    ]
    if not candidates:
        return None, "List xoay chỉ có 1 tài khoản (chính là tài khoản đang dùng)."

    if check_fresh:
        for acc in candidates:
            q = check_account_quota(acc["name"])
            acc["quota"] = q

    viable: list[dict[str, Any]] = []
    for acc in candidates:
        q = acc["quota"]
        low, _ = quota_is_low(q, threshold)
        if q.get("status") == "ok" and not low:
            viable.append(acc)

    if not viable:
        return None, "Không tìm thấy tài khoản nào trong list xoay còn đủ quota."

    if strategy == "round_robin":
        # Pick first viable after active_idx in pool order
        ordered = pool[active_idx + 1 :] + pool[: max(0, active_idx + (1 if allow_current_if_viable else 0))]
        viable_names = {v["name"] for v in viable}
        for acc in ordered:
            if acc["name"] in viable_names:
                return acc, "round_robin"
        return viable[0], "round_robin"

    # Default: best_quota (highest 5h remaining if present, else weekly remaining, then priority order)
    def score(acc: dict[str, Any]) -> tuple[float, float, int]:
        q = acc["quota"]
        win5 = get_5h_window(q)
        p_rem = win5.get("remaining_percent") if win5 else None
        s_rem = (q.get("secondary") or {}).get("remaining_percent")
        if not isinstance(s_rem, (int, float)):
            prim = q.get("primary") or {}
            if not is_5h_window(prim):
                s_rem = prim.get("remaining_percent")
        s_val = float(s_rem) if isinstance(s_rem, (int, float)) else 0.0
        p_val = float(p_rem) if isinstance(p_rem, (int, float)) else s_val
        return (p_val, s_val, -int(acc["order"]))

    viable.sort(key=score, reverse=True)
    return viable[0], "best_quota"


def rotate_now(reason: str = "xoay nhanh", check_fresh: bool = True) -> tuple[bool, str, str | None]:
    target, detail = choose_next_account(check_fresh=check_fresh)
    if target is None:
        add_log("warn", f"Xoay thất bại: {detail}")
        return False, detail, None
    ok, msg = switch_to_account(target["name"], reason=f"{reason} • {detail}")
    return ok, msg, target["name"] if ok else None


def classify_window_label(win: dict[str, Any] | None) -> str | None:
    if not isinstance(win, dict):
        return None
    secs = win.get("limit_window_seconds")
    if not isinstance(secs, (int, float)) or secs <= 0:
        return None
    if 14400 <= secs <= 21600:
        return "5h"
    if 432000 <= secs <= 864000:
        return "tuần"
    if 1728000 <= secs <= 3024000:
        return "tháng"
    if secs < 86400:
        return f"{int(round(secs / 3600))}g"
    return f"{int(round(secs / 86400))}ng"


def is_5h_window(win: dict[str, Any] | None) -> bool:
    return classify_window_label(win) == "5h"


def get_5h_window(quota: dict[str, Any] | None) -> dict[str, Any] | None:
    if not quota or quota.get("status") != "ok":
        return None
    for key in ("primary", "secondary"):
        win = quota.get(key)
        if is_5h_window(win):
            return win
    return None


def get_warmup_target_window(quota: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
    """Return the shortest valid rate-limit window (e.g. 5h, tuần, tháng) to warm up."""
    if not quota or quota.get("status") != "ok":
        return None, None
    candidates: list[tuple[float, dict[str, Any], str]] = []
    for key in ("primary", "secondary"):
        win = quota.get(key)
        if not isinstance(win, dict):
            continue
        secs = win.get("limit_window_seconds")
        label = classify_window_label(win)
        if isinstance(secs, (int, float)) and secs > 0 and label:
            candidates.append((float(secs), win, label))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: item[0])
    _, best_win, best_label = candidates[0]
    return best_win, best_label


def is_window_full(win: dict[str, Any] | None) -> bool:
    if not isinstance(win, dict):
        return False
    # If countdown has already started (reset_after_seconds < limit_window_seconds - 5), no warmup needed
    limit_s = win.get("limit_window_seconds")
    reset_s = win.get("reset_after_seconds")
    if isinstance(limit_s, (int, float)) and isinstance(reset_s, (int, float)):
        if limit_s > 0 and reset_s < limit_s - 5:
            return False
    used = win.get("used_percent")
    rem = win.get("remaining_percent")
    if isinstance(used, (int, float)) and used == 0:
        return True
    if isinstance(rem, (int, float)) and rem >= 100:
        return True
    return False


def needs_warmup(quota: dict[str, Any] | None) -> tuple[bool, str | None]:
    if not quota or quota.get("status") != "ok":
        return False, None
    if quota.get("limit_reached") is True or quota.get("allowed") is False:
        return False, None
    win, label = get_warmup_target_window(quota)
    if win is None or not label:
        return False, None
    if is_window_full(win):
        return True, label
    return False, label


def is_5h_full(quota: dict[str, Any] | None) -> bool:
    """Backward-compatible wrapper: True if shortest available window (5h/tuần/tháng) is full 100%."""
    ok, _ = needs_warmup(quota)
    return ok


RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"
MODELS_CACHE_FILE = CODEX_DIR / "models_cache.json"


def get_warmup_model() -> str:
    """Pick the lightest visible model from ~/.codex/models_cache.json (no hard-coded guess)."""
    try:
        if MODELS_CACHE_FILE.is_file():
            data = load_json_file(MODELS_CACHE_FILE) or {}
            models = data.get("models")
            if isinstance(models, list):
                visible = [
                    m for m in models
                    if isinstance(m, dict) and m.get("slug") and m.get("visibility") == "list"
                ]
                if visible:
                    # Prefer lowest-tier (highest priority number) visible model for minimal quota burn
                    visible.sort(key=lambda m: int(m.get("priority", 0)), reverse=True)
                    return str(visible[0]["slug"])
    except Exception:
        pass
    return "gpt-5.6-luna"


def warmup_account(name: str, prompt: str | None = None, force: bool = False) -> tuple[bool, str]:
    auth_path = get_account_dir(name) / "auth.json"
    if not auth_path.is_file():
        return False, f"Không tìm thấy thư mục tài khoản '{name}'."

    cfg = load_config()
    text = (prompt if prompt is not None else cfg["settings"].get("warmup_prompt", "Reply with OK")).strip()
    if not text:
        text = "Reply with OK"
    text = text[:200]

    if not force:
        with STATE_LOCK:
            last_ts = WARMUP_LAST_RUN.get(name, 0.0)
        elapsed = time.time() - last_ts
        if elapsed < WARMUP_COOLDOWN_SECONDS:
            wait_min = max(1, int((WARMUP_COOLDOWN_SECONDS - elapsed + 59) // 60))
            return False, f"'{name}' vừa được kích hoạt gần đây (chờ thêm ~{wait_min} phút)."

    data = load_json_file(auth_path)
    if data is None:
        return False, f"auth.json của '{name}' không hợp lệ."
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        return False, f"auth.json của '{name}' thiếu access_token."

    # Verify account actually has a valid quota window (5h / tuần / tháng) and is not rate-limited
    target_label = "quota"
    if not force:
        current_q = check_account_quota(name)
        if current_q.get("status") != "ok":
            return False, f"Không kiểm tra được quota của '{name}'."
        should_warm, lbl = needs_warmup(current_q)
        if lbl is None:
            return False, f"Tài khoản '{name}' không có cây quota nào để kích hoạt (bỏ qua)."
        target_label = lbl
        if not should_warm:
            return False, f"Cây {lbl} của '{name}' không còn ở mức 100% (bỏ qua)."
    else:
        with STATE_LOCK:
            cached_q = QUOTA_CACHE.get(name)
        if cached_q and cached_q.get("status") == "ok":
            _, lbl = get_warmup_target_window(cached_q)
            if lbl is None:
                return False, f"Tài khoản '{name}' không có cây quota nào để kích hoạt."
            target_label = lbl

    model = get_warmup_model()
    payload = json.dumps({
        "model": model,
        "instructions": "Reply with OK only.",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": text}]}],
        "store": False,
        "stream": True,
    }).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {tokens['access_token']}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "codex-cli",
        "originator": "codex_cli_rs",
    }
    account_id = tokens.get("account_id")
    if account_id:
        headers["ChatGPT-Account-Id"] = str(account_id)

    req = urllib.request.Request(RESPONSES_URL, data=payload, headers=headers, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            # Wait for response.completed so usage is committed and the reset countdown starts reliably
            for _ in range(200):
                line = resp.readline().decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if "response.completed" in line:
                    break
                if "response.failed" in line or "response.incomplete" in line:
                    add_log("warn", f"Kích hoạt {target_label} thất bại cho '{name}': {line[:80]}")
                    return False, f"Server trả về {line[:80]}."
    except urllib.error.HTTPError as e:
        msg = f"HTTP {e.code} {e.reason}"
        try:
            body = json.loads(e.read().decode("utf-8", errors="replace"))
            err = body.get("error")
            if isinstance(err, dict) and err.get("message"):
                msg = f"HTTP {e.code}: {err['message'][:160]}"
        except Exception:
            pass
        add_log("warn", f"Kích hoạt {target_label} thất bại cho '{name}': {msg}")
        return False, msg
    except Exception as e:
        add_log("warn", f"Kích hoạt {target_label} lỗi cho '{name}': {e}")
        return False, f"{type(e).__name__}: {e}"

    elapsed_s = time.time() - t0
    with STATE_LOCK:
        WARMUP_LAST_RUN[name] = time.time()

    # Re-check quota immediately so UI shows updated countdown
    q = check_account_quota(name)
    win_target, win_label = get_warmup_target_window(q)
    label_show = win_label or target_label
    rem = win_target.get("remaining_percent") if win_target else None
    reset_sec = win_target.get("reset_after_seconds") if win_target else None
    detail = ""
    if isinstance(rem, (int, float)):
        detail = f" (cây {label_show} còn {rem:.0f}%"
        if isinstance(reset_sec, (int, float)):
            detail += f", reset sau {int(reset_sec // 60)}p"
        detail += ")"
    add_log("success", f"Đã gửi prompt kích hoạt {label_show} cho '{name}' ({model}, {elapsed_s:.1f}s){detail}.")
    return True, f"Đã kích hoạt đồng hồ {label_show} cho '{name}' ({elapsed_s:.1f}s){detail}."


def warmup_all_full(only_enabled: bool = True) -> dict[str, Any]:
    items, _, _ = get_sorted_accounts()
    triggered = 0
    skipped = 0
    failed = 0
    details: list[str] = []

    for acc in items:
        if only_enabled and not acc["enabled"]:
            continue
        q = acc.get("quota") or {}
        if q.get("status") != "ok":
            q = check_account_quota(acc["name"])
        if not is_5h_full(q):
            continue
        ok, msg = warmup_account(acc["name"], force=False)
        if ok:
            triggered += 1
        elif "vừa được kích hoạt" in msg:
            skipped += 1
        else:
            failed += 1
            details.append(f"{acc['name']}: {msg}")

    summary = f"Kích hoạt quota 100%: {triggered} thành công, {skipped} bỏ qua (cooldown), {failed} lỗi."
    add_log("info", summary)
    return {
        "ok": True,
        "triggered": triggered,
        "skipped": skipped,
        "failed": failed,
        "message": summary,
        "details": details,
    }


def auto_rotate_loop() -> None:
    global LAST_AUTO_CHECK_AT, LAST_AUTO_STATUS
    while True:
        try:
            cfg = load_config()
            settings = cfg["settings"]
            interval = max(30, int(settings.get("interval_seconds", 120)))
            auto_rotate_on = bool(settings.get("auto_rotate", False))
            auto_warmup_on = bool(settings.get("auto_warmup", False))
            auto_check_on = bool(settings.get("auto_check_quota", True))

            if not auto_rotate_on and not auto_warmup_on and not auto_check_on:
                LAST_AUTO_STATUS = "Đang tắt"
                time.sleep(2)
                continue

            LAST_AUTO_CHECK_AT = now_iso()
            if auto_check_on:
                check_all_quotas()
            items, cfg, _ = get_sorted_accounts()

            if auto_rotate_on:
                active = next((a for a in items if a["is_active"]), None)
                if not active:
                    active = next((a for a in items if a["same_account_id_as_active"]), None)

                if not active:
                    LAST_AUTO_STATUS = "Không xác định được tài khoản đang dùng"
                else:
                    q = active.get("quota") if auto_check_on else check_account_quota(active["name"])
                    if not q or q.get("status") == "unknown":
                        q = check_account_quota(active["name"])
                    threshold = float(settings.get("threshold_percent", 5))
                    low, why = quota_is_low(q, threshold)
                    if low:
                        ok, msg, picked = rotate_now(reason=f"auto: {why}", check_fresh=True)
                        if ok and picked:
                            LAST_AUTO_STATUS = f"Đã tự xoay sang '{picked}' ({why})"
                        else:
                            wait_s, wait_acc, wait_lbl = get_next_reset_wait_seconds()
                            if wait_s and wait_acc:
                                wm, ws = divmod(wait_s, 60)
                                wh, wm = divmod(wm, 60)
                                w_txt = f"{wh}g{wm}p" if wh else f"{wm}p{ws}s"
                                LAST_AUTO_STATUS = f"Hết tài khoản • Chờ '{wait_acc}' hồi {wait_lbl} sau ~{w_txt}"
                            else:
                                LAST_AUTO_STATUS = f"Cần xoay ({why}) nhưng lỗi: {msg}"
                    elif q.get("status") != "ok":
                        LAST_AUTO_STATUS = f"Không kiểm tra được quota của '{active['name']}' ({q.get('error')})"
                    else:
                        p_rem = (q.get("primary") or {}).get("remaining_percent")
                        p_txt = f"{p_rem:.0f}%" if isinstance(p_rem, (int, float)) else "unknown"
                        LAST_AUTO_STATUS = f"'{active['name']}' ổn định (5h còn {p_txt})"
            else:
                LAST_AUTO_STATUS = "Auto-Rotate tắt"

            if auto_check_on:
                LAST_AUTO_STATUS += " • Tự làm mới quota: BẬT"
            else:
                LAST_AUTO_STATUS += " • Tự làm mới quota: TẮT"

            if auto_warmup_on:
                LAST_AUTO_STATUS += " • Tự động tiêu hao: BẬT"
                for acc in items:
                    if not acc["enabled"]:
                        continue
                    q = acc.get("quota") or {}
                    should_warm, _ = needs_warmup(q)
                    if should_warm:
                        with STATE_LOCK:
                            last_ts = WARMUP_LAST_RUN.get(acc["name"], 0.0)
                        if time.time() - last_ts >= WARMUP_COOLDOWN_SECONDS:
                            warmup_account(acc["name"], force=False)
            else:
                LAST_AUTO_STATUS += " • Tự động tiêu hao: TẮT"

            time.sleep(interval)
        except Exception as e:
            LAST_AUTO_STATUS = f"Lỗi watcher: {e}"
            add_log("error", f"Auto-rotate lỗi: {e}")
            time.sleep(10)


class ManagerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        # Basic CSRF guard for local POST requests
        origin = self.headers.get("Origin")
        if origin and not (
            origin.startswith(f"http://{DEFAULT_HOST}") or origin.startswith("http://localhost")
        ):
            raise PermissionError("Invalid origin")
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/" or path == "/index.html":
            if not HTML_FILE.is_file():
                self._send_json(500, {"ok": False, "error": "Thiếu manager.html"})
                return
            html = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return

        if path == "/api/state":
            items, cfg, active_meta = get_sorted_accounts()
            with STATE_LOCK:
                logs = list(ACTIVITY_LOG)
            self._send_json(200, {
                "ok": True,
                "active_path": str(ACTIVE_AUTH),
                "active_meta": active_meta,
                "settings": cfg["settings"],
                "auto_status": {
                    "last_check_at": LAST_AUTO_CHECK_AT,
                    "message": LAST_AUTO_STATUS,
                },
                "accounts": items,
                "logs": logs,
                "startup_enabled": is_startup_enabled(),
                "pending_sessions": list(LAST_PENDING_SESSIONS),
                "token_stats": compute_local_token_stats(force=False),
            })
            return

        if path == "/api/token-stats":
            self._send_json(200, {"ok": True, "token_stats": compute_local_token_stats(force=True)})
            return

        if path == "/api/account/oauth-login/status":
            with STATE_LOCK:
                st = dict(OAUTH_LOGIN_STATE)
            self._send_json(200, {"ok": True, "login": st})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            body = self._read_json_body()
        except PermissionError as e:
            self._send_json(403, {"ok": False, "error": str(e)})
            return
        except Exception as e:
            self._send_json(400, {"ok": False, "error": f"Body lỗi: {e}"})
            return

        if path == "/api/check":
            if body.get("all"):
                check_all_quotas()
                self._send_json(200, {"ok": True})
                return
            name = str(body.get("name", "")).strip()
            if not name:
                self._send_json(400, {"ok": False, "error": "Thiếu tên tài khoản"})
                return
            res = check_account_quota(name)
            self._send_json(200, {"ok": True, "quota": res})
            return

        if path == "/api/switch":
            name = str(body.get("name", "")).strip()
            if not name:
                self._send_json(400, {"ok": False, "error": "Thiếu tên tài khoản"})
                return
            ok, msg = switch_to_account(name, reason="thủ công")
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/rotate":
            check_fresh = bool(body.get("check_fresh", True))
            ok, msg, picked = rotate_now(reason="xoay nhanh", check_fresh=check_fresh)
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "picked": picked})
            return

        if path == "/api/save-active":
            name = str(body.get("name", "")).strip()
            force = bool(body.get("force", False))
            if not name:
                self._send_json(400, {"ok": False, "error": "Thiếu tên tài khoản"})
                return
            ok, msg = save_active_to_account(name, force=force)
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/account/oauth-login/start":
            ok, msg = start_oauth_login(
                name=str(body.get("name", "")),
                note=str(body.get("note", "")),
                enabled=bool(body.get("enabled", True)),
            )
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/account/oauth-login/cancel":
            ok, msg = cancel_oauth_login()
            self._send_json(200, {"ok": ok, "message": msg})
            return

        if path == "/api/account/add":
            ok, msg, created = add_account(
                name=str(body.get("name", "")),
                auth_text=body.get("auth_text"),
                source=str(body.get("source", "json")),
                note=str(body.get("note", "")),
                enabled=bool(body.get("enabled", True)),
            )
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "name": created})
            return

        if path == "/api/account/rename":
            ok, msg = rename_account(str(body.get("old_name", "")), str(body.get("new_name", "")))
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/account/replace-auth":
            ok, msg = replace_account_auth(str(body.get("name", "")).strip(), str(body.get("auth_text", "")))
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/account/delete":
            ok, msg = delete_account(str(body.get("name", "")).strip())
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/startup":
            ok, msg = set_startup_enabled(bool(body.get("enabled", False)))
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "startup_enabled": is_startup_enabled()})
            return

        if path == "/api/startup":
            ok, msg = set_startup_enabled(bool(body.get("enabled", False)))
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "startup_enabled": is_startup_enabled()})
            return

        if path == "/api/app/restart":
            auto_resume = body.get("auto_resume_cli")
            ok, msg, pending = restart_chatgpt_app(
                auto_resume_cli=bool(auto_resume) if auto_resume is not None else None
            )
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "pending_sessions": pending})
            return

        if path == "/api/sessions/scan":
            pending = scan_unfinished_sessions()
            with STATE_LOCK:
                LAST_PENDING_SESSIONS[:] = pending
            self._send_json(200, {"ok": True, "pending_sessions": pending})
            return

        if path == "/api/sessions/resume":
            tid = str(body.get("thread_id", "")).strip()
            cfg = load_config()
            prompt = str(body.get("prompt") or cfg["settings"].get("continue_prompt") or "Tiếp tục công việc đang dở ở bước vừa rồi.").strip()
            t_meta = load_thread_metadata_map().get(tid, {})
            ok, msg = trigger_cli_resume_background(tid, prompt, cwd=t_meta.get("cwd"))
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/sessions/clear":
            with STATE_LOCK:
                LAST_PENDING_SESSIONS.clear()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/usage-history/clear":
            save_usage_history({"accounts": {}})
            with STATE_LOCK:
                TOKEN_STATS_CACHE["ts"] = 0.0
            add_log("warn", "Đã xóa lịch sử tiêu hao & hồi quota của các tài khoản.")
            self._send_json(200, {"ok": True})
            return

        if path == "/api/account/reorder":
            order_list = body.get("order")
            if not isinstance(order_list, list) or not all(isinstance(x, str) for x in order_list):
                self._send_json(400, {"ok": False, "error": "Danh sách thứ tự không hợp lệ"})
                return
            items, cfg, _ = get_sorted_accounts()
            valid_names = {a["name"] for a in items}
            seen: set[str] = set()
            final_order: list[str] = []
            for n in order_list:
                if n in valid_names and n not in seen:
                    final_order.append(n)
                    seen.add(n)
            for a in items:
                if a["name"] not in seen:
                    final_order.append(a["name"])
            for new_order, n in enumerate(final_order, start=1):
                cfg["accounts"][n]["order"] = new_order
            save_config(cfg)
            add_log("info", "Đã cập nhật thứ tự ưu tiên tài khoản.")
            self._send_json(200, {"ok": True, "order": final_order})
            return

        if path == "/api/account/update":
            name = str(body.get("name", "")).strip()
            if not name:
                self._send_json(400, {"ok": False, "error": "Thiếu tên tài khoản"})
                return
            items, cfg, _ = get_sorted_accounts()
            if name not in cfg["accounts"]:
                self._send_json(404, {"ok": False, "error": f"Không tìm thấy '{name}'"})
                return
            if "enabled" in body:
                cfg["accounts"][name]["enabled"] = bool(body["enabled"])
                state_lbl = "đưa vào" if body["enabled"] else "loại khỏi"
                add_log("info", f"Đã {state_lbl} list xoay: '{name}'.")
            if "note" in body:
                cfg["accounts"][name]["note"] = str(body["note"])[:200]
            move = body.get("move")
            if move in ("up", "down"):
                ordered_names = [a["name"] for a in items]
                if name in ordered_names:
                    idx = ordered_names.index(name)
                    swap_idx = idx - 1 if move == "up" else idx + 1
                    if 0 <= swap_idx < len(ordered_names):
                        ordered_names[idx], ordered_names[swap_idx] = ordered_names[swap_idx], ordered_names[idx]
                        for new_order, n in enumerate(ordered_names, start=1):
                            cfg["accounts"][n]["order"] = new_order
            save_config(cfg)
            self._send_json(200, {"ok": True})
            return

        if path == "/api/refresh-token":
            if body.get("all_expired"):
                items, _, _ = get_sorted_accounts()
                refreshed = 0
                failed = 0
                details: list[str] = []
                for a in items:
                    if a["meta"].get("token_expired") or (a["quota"] or {}).get("status") == "expired":
                        ok, msg = refresh_account_token(a["name"])
                        if ok:
                            refreshed += 1
                        else:
                            failed += 1
                            details.append(f"{a['name']}: {msg}")
                self._send_json(200, {
                    "ok": True,
                    "refreshed": refreshed,
                    "failed": failed,
                    "message": f"Đã refresh {refreshed} tài khoản, lỗi {failed}.",
                    "details": details,
                })
                return
            name = str(body.get("name", "")).strip()
            if not name:
                self._send_json(400, {"ok": False, "error": "Thiếu tên tài khoản"})
                return
            ok, msg = refresh_account_token(name)
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/warmup":
            if body.get("all_full"):
                only_enabled = bool(body.get("only_enabled", True))
                res = warmup_all_full(only_enabled=only_enabled)
                self._send_json(200, res)
                return
            name = str(body.get("name", "")).strip()
            if not name:
                self._send_json(400, {"ok": False, "error": "Thiếu tên tài khoản"})
                return
            force = bool(body.get("force", True))
            prompt = body.get("prompt")
            ok, msg = warmup_account(name, prompt=str(prompt) if prompt is not None else None, force=force)
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/settings":
            cfg = load_config()
            s = cfg["settings"]
            if "auto_rotate" in body:
                s["auto_rotate"] = bool(body["auto_rotate"])
            if "auto_save_before_switch" in body:
                s["auto_save_before_switch"] = bool(body["auto_save_before_switch"])
            if "auto_refresh_token" in body:
                s["auto_refresh_token"] = bool(body["auto_refresh_token"])
            if "auto_check_quota" in body:
                s["auto_check_quota"] = bool(body["auto_check_quota"])
            if "auto_warmup" in body:
                s["auto_warmup"] = bool(body["auto_warmup"])
            if "auto_restart_app" in body:
                s["auto_restart_app"] = bool(body["auto_restart_app"])
            if "auto_resume_cli" in body:
                s["auto_resume_cli"] = bool(body["auto_resume_cli"])
            if "continue_prompt" in body:
                s["continue_prompt"] = str(body["continue_prompt"]).strip()[:300] or "Tiếp tục công việc đang dở ở bước vừa rồi."
            if "warmup_prompt" in body:
                s["warmup_prompt"] = str(body["warmup_prompt"]).strip()[:200] or "Reply with OK"
            if "threshold_percent" in body:
                val = max(0, min(90, int(body["threshold_percent"])))
                s["threshold_percent"] = val
            if "interval_seconds" in body:
                val = max(30, min(3600, int(body["interval_seconds"])))
                s["interval_seconds"] = val
            if body.get("strategy") in ("best_quota", "round_robin"):
                s["strategy"] = body["strategy"]
            save_config(cfg)
            add_log(
                "info",
                f"Cập nhật cài đặt: Auto={'BẬT' if s['auto_rotate'] else 'TẮT'}, "
                f"ngưỡng<={s['threshold_percent']}%, chu kỳ={s['interval_seconds']}s, chiến lược={s['strategy']}.",
            )
            self._send_json(200, {"ok": True, "settings": s})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})


def main() -> int:
    parser = argparse.ArgumentParser(description="Codex Account Manager")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    url = f"http://{DEFAULT_HOST}:{args.port}"
    add_log("info", "Khởi động Codex Account Manager.")
    t = threading.Thread(target=auto_rotate_loop, daemon=True)
    t.start()

    try:
        server = ThreadingHTTPServer((DEFAULT_HOST, args.port), ManagerHandler)
    except OSError as e:
        print(f"[INFO] Không bind được cổng {args.port} ({e}). Có thể manager đang chạy sẵn tại {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    print(f"Codex Account Manager đang chạy tại: {url}")
    print("Nhấn Ctrl+C để dừng.")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã dừng server.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
