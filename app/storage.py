"""Kolik místa zabírá radar: fotky, náhledy, mezipaměť, databáze + volné místo na disku.
Procházení složek je na slabém stroji pomalé, proto se výsledek drží 10 minut v paměti."""
import os
import shutil
import threading
import time
from datetime import date, timedelta

from . import db

_cache = {"t": 0, "v": None}
_lock = threading.Lock()
TTL = 600


def _dir_size(path: str):
    """(bajty, počet souborů); u snapshots zvlášť originály a GDPR kopie a součty po dnech."""
    total = files = 0
    for root, _, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(root, n))
                files += 1
            except OSError:
                pass
    return total, files


def _snapshots():
    orig = gdpr = files = 0
    per_day: dict = {}
    base = db.SNAP_DIR
    for root, _, names in os.walk(base):
        rel = os.path.relpath(root, base)
        parts = rel.split(os.sep)
        day = "-".join(parts) if len(parts) == 3 else None   # snapshots/RRRR/MM/DD
        for n in names:
            try:
                sz = os.path.getsize(os.path.join(root, n))
            except OSError:
                continue
            files += 1
            if n.endswith(".gdpr.jpg"):
                gdpr += sz
            else:
                orig += sz
            if day:
                per_day[day] = per_day.get(day, 0) + sz
    return orig, gdpr, files, per_day


def compute(retention_days: int = 0) -> dict:
    orig, gdpr, snap_files, per_day = _snapshots()
    thumbs, _ = _dir_size(db.THUMB_DIR)
    cache, cache_files = _dir_size(db.CACHE_DIR)
    dbsize = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            dbsize += os.path.getsize(db.DB_PATH + suffix)
        except OSError:
            pass
    du = shutil.disk_usage(db.DATA_DIR)
    radar = orig + gdpr + thumbs + cache + dbsize

    # přírůstek: průměr za posledních 7 celých dní (dnešek se nepočítá, ještě není kompletní)
    today = date.today()
    last7 = [(today - timedelta(days=i)).isoformat() for i in range(1, 8)]
    known = [per_day[d] for d in last7 if d in per_day]
    daily = sum(known) / len(known) if known else None

    out = {
        "orig": orig, "gdpr": gdpr, "thumbs": thumbs, "cache": cache, "cache_files": cache_files,
        "db": dbsize, "snap_files": snap_files, "radar": radar,
        "disk_total": du.total, "disk_used": du.used, "disk_free": du.free,
        "other": max(0, du.used - radar),
        "daily": daily, "days_measured": len(known),
        "oldest_day": min(per_day) if per_day else None,
    }
    if daily:
        out["days_to_full"] = du.free / daily
        if retention_days:
            # ustálený stav: fotky za N dní + náhledy/DB/mezipaměť přibližně jako teď
            out["steady"] = daily * retention_days + thumbs + cache + dbsize
    return out


def get(retention_days: int = 0, fresh: bool = False) -> dict:
    with _lock:
        if not fresh and _cache["v"] and time.time() - _cache["t"] < TTL and _cache.get("r") == retention_days:
            return _cache["v"]
    v = compute(retention_days)
    with _lock:
        _cache.update(t=time.time(), v=v, r=retention_days)
    return v


def clear_cache_dir() -> int:
    """Smaže vyrenderované fotky s overlayem (vzniknou znovu při zobrazení)."""
    n = 0
    for name in os.listdir(db.CACHE_DIR):
        try:
            os.remove(os.path.join(db.CACHE_DIR, name))
            n += 1
        except OSError:
            pass
    with _lock:
        _cache["v"] = None
    return n


def human(b) -> str:
    if b is None:
        return "–"
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(b) < 1024 or unit == "TB":
            return f"{b:.0f} {unit}" if unit in ("B", "kB") else f"{b:.1f} {unit}".replace(".", ",")
        b /= 1024
