"""
Rolling SQLite database backup & safe restore manager.

Maintains 4 rolling slots in TWOCENTS_BACKUP_DIR:
  - pre_action : Snapshot taken right before any write/mutation (one operation behind)
  - hourly     : Rolling snapshot updated every >= 1 hour
  - daily      : Rolling snapshot updated every >= 24 hours
  - weekly     : Rolling snapshot updated every >= 7 days
"""

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import DB_PATH, BACKUP_DIR

_BACKUP_LOCK = threading.Lock()

SLOTS = {
    "pre_action": {"title": "Before Last Change", "interval_secs": 0},
    "hourly":     {"title": "Hourly Backup",      "interval_secs": 3600},
    "daily":      {"title": "Daily Backup",       "interval_secs": 86400},
    "weekly":     {"title": "Weekly Backup",      "interval_secs": 604800},
}


def _meta_path() -> Path:
    return Path(BACKUP_DIR) / "backups.json"


def _slot_path(slot: str) -> Path:
    return Path(BACKUP_DIR) / f"{slot}.db"


def _load_meta() -> dict:
    mp = _meta_path()
    if mp.is_file():
        try:
            return json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_meta(meta: dict) -> None:
    d = Path(BACKUP_DIR)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "backups.json.tmp"
    tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_meta_path())


def _sqlite_copy(src_path: str, dst_path: Path) -> int:
    """Consistent hot backup using SQLite's native online backup API + atomic replace."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.with_suffix(".db.tmp")
    if tmp.exists():
        tmp.unlink()
    src = sqlite3.connect(src_path, timeout=30.0)
    dst = sqlite3.connect(str(tmp), timeout=30.0)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    tmp.replace(dst_path)
    return dst_path.stat().st_size


def snapshot_slot(slot: str, label: str = "") -> dict:
    """Write a fresh SQLite snapshot into the specified slot."""
    if slot not in SLOTS:
        raise ValueError(f"Unknown backup slot: {slot}")
    if not Path(DB_PATH).is_file():
        return {"ok": False, "error": "Database file does not exist yet"}
    with _BACKUP_LOCK:
        size = _sqlite_copy(DB_PATH, _slot_path(slot))
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = _load_meta()
        meta[slot] = {
            "slot": slot,
            "title": SLOTS[slot]["title"],
            "label": label or SLOTS[slot]["title"],
            "created_at": now_iso,
            "epoch": now_ts,
            "size_bytes": size,
        }
        _save_meta(meta)
        return {"ok": True, **meta[slot]}


def snapshot_pre_action(label: str) -> None:
    """Capture the 'one action behind' snapshot before any local DB write."""
    try:
        snapshot_slot("pre_action", label=label[:140])
    except Exception:
        pass


def maybe_run_scheduled_backups(force: bool = False) -> dict:
    """Update hourly, daily, and weekly rolling backups when their interval has elapsed."""
    if not Path(DB_PATH).is_file():
        return {"updated": []}
    updated = []
    now_ts = time.time()
    meta = _load_meta()
    for slot in ("hourly", "daily", "weekly"):
        sp = _slot_path(slot)
        info = meta.get(slot) or {}
        last_ep = float(info.get("epoch") or 0)
        interval = SLOTS[slot]["interval_secs"]
        if force or (not sp.is_file()) or ((now_ts - last_ep) >= interval):
            snapshot_slot(slot, label=f"Scheduled {slot} snapshot")
            updated.append(slot)
    return {"updated": updated}


def list_backups() -> list[dict]:
    """List all 4 rolling backup slots with live availability & age metadata."""
    meta = _load_meta()
    now_ts = time.time()
    out = []
    for slot, cfg in SLOTS.items():
        sp = _slot_path(slot)
        exists = sp.is_file()
        info = meta.get(slot) or {}
        epoch = float(info.get("epoch") or (sp.stat().st_mtime if exists else 0))
        created_at = info.get("created_at") or (
            datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if exists else None
        )
        out.append({
            "slot": slot,
            "title": cfg["title"],
            "available": exists,
            "label": info.get("label") or cfg["title"],
            "created_at": created_at,
            "age_seconds": int(max(0, now_ts - epoch)) if exists else None,
            "size_bytes": sp.stat().st_size if exists else 0,
        })
    return out


def restore_backup(slot: str) -> dict:
    """Verify integrity of backup slot, save a safety copy, and restore into live DB."""
    if slot not in SLOTS:
        raise ValueError(f"Invalid backup slot: {slot}")
    sp = _slot_path(slot)
    if not sp.is_file():
        raise FileNotFoundError(f"Backup slot '{slot}' has no snapshot yet")

    # Verify backup integrity before touching live DB
    chk = sqlite3.connect(str(sp), timeout=15.0)
    try:
        res = chk.execute("PRAGMA integrity_check").fetchone()
        if not res or res[0] != "ok":
            raise RuntimeError(f"Backup integrity check failed: {res}")
    finally:
        chk.close()

    with _BACKUP_LOCK:
        # Safety copy of current state before overwriting
        if Path(DB_PATH).is_file():
            try:
                _sqlite_copy(DB_PATH, Path(BACKUP_DIR) / "pre_restore_safety.db")
            except Exception:
                pass

        # Restore via SQLite online backup API so active connections remain valid
        src = sqlite3.connect(str(sp), timeout=30.0)
        dst = sqlite3.connect(DB_PATH, timeout=30.0)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()

    return {"ok": True, "restored_slot": slot, "title": SLOTS[slot]["title"]}
