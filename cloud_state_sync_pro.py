"""
Cloud State Sync Pro (Zero-Dependency Private GitHub Gist Persistence)
--------------------------------------------------------------------
Prevents loss of today's signals, track records, and user accounts across
Render Free Tier redeploys/restarts without modifying app.py or signal_engine.py.

Uses GITHUB_TOKEN (and optional BACKUP_GIST_ID) to store a Private GitHub Gist.
- On startup (before app imports): restores & smart-merges tracked JSON files
  without ever deleting or overwriting older historical entries.
- Background thread (every 90s + atexit): backs up modified JSON files.
"""

import atexit
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

TRACKED_FILES = (
    "daily_signal_journal.json",
    "daily_journal_pro.json",
    "track_record.json",
    "users.json",
    "payment_requests.json",
    "news_signal_pro_state.json",
)

GIST_DESCRIPTION = "AKAMAI AI SIGNAL — Auto State Backup (Private)"
_GIST_ID_CACHE_FILE = os.path.join(BASE_DIR, ".backup_gist_id")
_SYNC_INTERVAL_SEC = 90

_sync_lock = threading.Lock()
_sync_started = False
_cached_gist_id = ""
_last_hashes = {}
_status = {
    "enabled": False,
    "provider": "github_gist",
    "restored_on_boot": False,
    "restored_files": [],
    "last_sync_utc": None,
    "last_error": None,
    "files_synced": [],
    "gist_id_masked": None,
}


def _get_token() -> str:
    return (
        os.environ.get("GITHUB_BACKUP_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or ""
    ).strip()


def _mask_id(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 8:
        return "***"
    return f"{val[:4]}...{val[-4:]}"


def _gh_request(method: str, path: str, token: str, payload=None, timeout: float = 6.0):
    url = f"https://api.github.com{path}"
    data = None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "akamai-ai-signal-sync/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def _find_or_remember_gist_id(token: str) -> str:
    global _cached_gist_id
    env_id = os.environ.get("BACKUP_GIST_ID", "").strip()
    if env_id:
        _cached_gist_id = env_id
        return env_id
    if _cached_gist_id:
        return _cached_gist_id
    if os.path.isfile(_GIST_ID_CACHE_FILE):
        try:
            with open(_GIST_ID_CACHE_FILE, "r", encoding="utf-8") as f:
                gid = f.read().strip()
                if gid:
                    _cached_gist_id = gid
                    return gid
        except Exception:
            pass
    try:
        gists = _gh_request("GET", "/gists?per_page=30", token)
        if isinstance(gists, list):
            for g in gists:
                if (g.get("description") or "").strip() == GIST_DESCRIPTION and not g.get("public", True):
                    gid = (g.get("id") or "").strip()
                    if gid:
                        _cached_gist_id = gid
                        try:
                            with open(_GIST_ID_CACHE_FILE, "w", encoding="utf-8") as cf:
                                cf.write(gid)
                        except Exception:
                            pass
                        return gid
    except Exception as exc:
        _status["last_error"] = f"gist_lookup: {exc}"
    return ""


def _entry_key(item):
    if not isinstance(item, dict):
        return json.dumps(item, sort_keys=True, ensure_ascii=False)
    for k in ("id", "signal_id", "uid"):
        if item.get(k):
            return f"{k}:{item[k]}"
    return "|".join(
        str(item.get(k, ""))
        for k in ("date", "time_utc", "time", "ts", "timestamp", "symbol", "side", "signal", "entry")
    )


def _merge_json_data(local_data, remote_data):
    """Non-destructive merge: keeps all historical records from both local and remote."""
    if local_data is None:
        return remote_data
    if remote_data is None:
        return local_data

    if isinstance(local_data, list) and isinstance(remote_data, list):
        merged = []
        seen = {}
        for item in remote_data + local_data:
            k = _entry_key(item)
            if k in seen:
                idx = seen[k]
                # Prefer the entry with more completed outcome flags (tp1_hit/tp2_hit/tp3_hit/sl_hit)
                if isinstance(item, dict) and isinstance(merged[idx], dict):
                    old_score = sum(1 for f in ("tp1_hit", "tp2_hit", "tp3_hit", "sl_hit", "closed") if merged[idx].get(f))
                    new_score = sum(1 for f in ("tp1_hit", "tp2_hit", "tp3_hit", "sl_hit", "closed") if item.get(f))
                    if new_score >= old_score:
                        merged[idx] = {**merged[idx], **item}
                else:
                    merged[idx] = item
            else:
                seen[k] = len(merged)
                merged.append(item)
        return merged

    if isinstance(local_data, dict) and isinstance(remote_data, dict):
        merged = dict(remote_data)
        for k, v in local_data.items():
            if k not in merged:
                merged[k] = v
            elif isinstance(v, list) and isinstance(merged[k], list):
                merged[k] = _merge_json_data(v, merged[k])
            elif isinstance(v, dict) and isinstance(merged[k], dict):
                merged[k] = _merge_json_data(v, merged[k])
            else:
                merged[k] = v
        return merged

    return local_data


def _safe_load_json(raw_text: str):
    try:
        if not raw_text or not raw_text.strip():
            return None
        return json.loads(raw_text)
    except Exception:
        return None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def restore_state_from_cloud() -> bool:
    """Called once on boot BEFORE app.py reads JSON files."""
    token = _get_token()
    if not token:
        _status["enabled"] = False
        return False

    _status["enabled"] = True
    gid = _find_or_remember_gist_id(token)
    if not gid:
        return False

    _status["gist_id_masked"] = _mask_id(gid)
    try:
        gist = _gh_request("GET", f"/gists/{gid}", token)
        files = gist.get("files") or {}
        restored = []
        for fname in TRACKED_FILES:
            fobj = files.get(fname)
            if not fobj:
                continue
            remote_raw = fobj.get("content") or ""
            if fobj.get("truncated") and fobj.get("raw_url"):
                try:
                    req = urllib.request.Request(
                        fobj["raw_url"],
                        headers={"Authorization": f"Bearer {token}", "User-Agent": "akamai-ai-signal-sync/1.0"},
                    )
                    with urllib.request.urlopen(req, timeout=8.0) as r:
                        remote_raw = r.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
            remote_data = _safe_load_json(remote_raw)
            if remote_data is None:
                continue

            local_path = os.path.join(BASE_DIR, fname)
            local_data = None
            if os.path.isfile(local_path):
                try:
                    with open(local_path, "r", encoding="utf-8", errors="replace") as lf:
                        local_data = _safe_load_json(lf.read())
                except Exception:
                    local_data = None

            merged = _merge_json_data(local_data, remote_data)
            merged_raw = json.dumps(merged, ensure_ascii=False, indent=2)
            local_raw = ""
            if os.path.isfile(local_path):
                try:
                    with open(local_path, "r", encoding="utf-8", errors="replace") as lf:
                        local_raw = lf.read()
                except Exception:
                    local_raw = ""

            if merged_raw != local_raw:
                tmp_path = local_path + ".sync.tmp"
                with open(tmp_path, "w", encoding="utf-8") as tf:
                    tf.write(merged_raw)
                os.replace(tmp_path, local_path)
                restored.append(fname)
            _last_hashes[fname] = _sha256_text(merged_raw)

        _status["restored_on_boot"] = True
        _status["restored_files"] = restored
        _status["last_error"] = None
        if restored:
            print(f"[Cloud State Sync] Restored/merged from private Gist: {restored}")
        return True
    except Exception as exc:
        _status["last_error"] = f"restore: {exc}"
        print(f"[Cloud State Sync] restore warning: {exc}")
        return False


def sync_state_to_cloud(force: bool = False) -> bool:
    """Backs up modified non-empty tracked JSON files to the Private GitHub Gist."""
    global _cached_gist_id
    token = _get_token()
    if not token:
        return False

    with _sync_lock:
        payload_files = {}
        new_hashes = {}
        for fname in TRACKED_FILES:
            local_path = os.path.join(BASE_DIR, fname)
            if not os.path.isfile(local_path):
                continue
            try:
                with open(local_path, "r", encoding="utf-8", errors="replace") as lf:
                    raw = lf.read()
                parsed = _safe_load_json(raw)
                if parsed is None:
                    continue
                if isinstance(parsed, (list, dict)) and len(parsed) == 0:
                    continue
                h = _sha256_text(raw)
                new_hashes[fname] = h
                if force or _last_hashes.get(fname) != h:
                    payload_files[fname] = {"content": raw}
            except Exception:
                continue

        if not payload_files:
            return True

        try:
            gid = _find_or_remember_gist_id(token)
            if gid:
                _gh_request(
                    "PATCH",
                    f"/gists/{gid}",
                    token,
                    payload={"description": GIST_DESCRIPTION, "files": payload_files},
                )
            else:
                created = _gh_request(
                    "POST",
                    "/gists",
                    token,
                    payload={
                        "description": GIST_DESCRIPTION,
                        "public": False,
                        "files": payload_files,
                    },
                )
                gid = (created.get("id") or "").strip()
                if gid:
                    _cached_gist_id = gid
                    try:
                        with open(_GIST_ID_CACHE_FILE, "w", encoding="utf-8") as cf:
                            cf.write(gid)
                    except Exception:
                        pass

            for fname in payload_files:
                _last_hashes[fname] = new_hashes[fname]
            _status["enabled"] = True
            _status["gist_id_masked"] = _mask_id(gid)
            _status["last_sync_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            _status["files_synced"] = sorted(new_hashes.keys())
            _status["last_error"] = None
            return True
        except Exception as exc:
            _status["last_error"] = f"sync: {exc}"
            return False


def start_cloud_state_sync(app=None):
    """Starts the background auto-sync thread and registers /api/pro/backup_status."""
    global _sync_started
    if app is not None and "/api/pro/backup_status" not in {r.rule for r in app.url_map.iter_rules()}:
        from flask import jsonify

        @app.route("/api/pro/backup_status")
        def api_pro_backup_status():
            return jsonify({"ok": True, **_status})

    if _sync_started:
        return
    _sync_started = True

    if not _get_token():
        _status["enabled"] = False
        return

    _status["enabled"] = True
    atexit.register(lambda: sync_state_to_cloud(force=False))

    def _loop():
        time.sleep(20)
        sync_state_to_cloud(force=False)
        while True:
            time.sleep(_SYNC_INTERVAL_SEC)
            try:
                sync_state_to_cloud(force=False)
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True).start()