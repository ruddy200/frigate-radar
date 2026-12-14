"""SQLite storage: průjezdy + nastavení."""
import json
import os
import sqlite3
import threading

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "speed.db")
SNAP_DIR = os.path.join(DATA_DIR, "snapshots")
CACHE_DIR = os.path.join(DATA_DIR, "cache")      # fotky s overlayem (maže se při změně nastavení)
THUMB_DIR = os.path.join(DATA_DIR, "thumbs")     # náhledy bez overlaye
SIGN_PATH = os.path.join(DATA_DIR, "sign.png")   # vlastní obrázek značky

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS passes (
    id          INTEGER PRIMARY KEY,
    event_id    TEXT UNIQUE,
    camera      TEXT,
    label       TEXT,
    ts          REAL NOT NULL,          -- unix čas (UTC)
    ts_local    TEXT NOT NULL,          -- 'YYYY-MM-DD HH:MM:SS' v místním čase
    speed_avg   REAL,                   -- surová rychlost z Frigate (km/h), bez kalibrace
    speed_max   REAL,
    direction   TEXT,                   -- 'L2R' / 'R2L' / NULL
    score       REAL,
    photo       TEXT,                   -- originál, relativní cesta v snapshots/
    photo_gdpr  TEXT,                   -- anonymizovaná kopie (nebo stejná cesta, když nebyl nikdo vidět)
    persons     INTEGER,                -- počet detekovaných osob (NULL = nezpracováno)
    excluded    INTEGER NOT NULL DEFAULT 0,
    note        TEXT,
    ts_end      REAL,                   -- konec sledování objektu (pro párování kamer)
    path        TEXT,                   -- dráha z Frigate [[x, y, t], ...] (JSON)
    radar_raw   REAL,                   -- rychlost z dráhy v šířkách obrazu/s (před kalibrací)
    radar_n     INTEGER,                -- počet bodů dráhy použitých pro výpočet
    group_id    INTEGER                 -- id prvního měření stejného auta (víc kamer = jeden průjezd)
);
CREATE INDEX IF NOT EXISTS ix_passes_ts_local ON passes(ts_local);
CREATE INDEX IF NOT EXISTS ix_passes_ts ON passes(ts);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

DEFAULTS = {
    # filtr událostí
    "camera": "",                       # kamery oddělené čárkou, prázdné = libovolná
    "zone": "silnice",
    "labels": "car,motorcycle,bus,truck",
    # měření
    "speed_limit": 50,
    "calibration": 1.0,                 # násobí se surová rychlost (kamery bez vlastní kalibrace)
    "cam_calibration": "",              # 'cam2hq=1.0, cam1hq=1.0' – kalibrace pro jednotlivé kamery
    "group_window": 8.0,                  # s – měření z různých kamer blíž než tohle = stejné auto (0 = nepárovat)
    "prefer_camera": "",                # prázdné = průměr ze všech kamer, jinak rychlost z téhle kamery
    "photo_camera": "",                 # fotka průjezdu přednostně z téhle kamery
    # zdroj rychlosti: 'frigate' = odhad Frigate ze zóny, 'radar' = výpočet radaru z dráhy auta
    "speed_source": "frigate",          # výchozí pro kamery, které nejsou v seznamu níže
    "speed_source_cam": "",             # 'cam2hq=frigate, cam1hq=radar'
    "radar_scale": "",                  # 'cam1hq=76.7' – km/h na 1 šířku obrazu za sekundu (kalibrace radaru)
    # odkazy na záznam ve Frigate
    "frigate_public_url": "",           # 'https://frigate.ruddy.cz' – adresa Frigate pro prohlížeč (prázdné = bez odkazů)
    "recording_cameras": "",            # 'cam2hq=cam2lq, cam1hq=cam1lq' – kamera s nepřetržitým záznamem
    "clip_before": 5,                   # s před začátkem průjezdu
    "clip_after": 3,                    # s po konci průjezdu
    "min_speed": 5,                     # mimo rozsah => automaticky vyřazeno
    "max_speed": 150,
    "dir_l2r": "→ doprava",
    "dir_r2l": "← doleva",
    # fotky
    "snapshot_crop": False,
    "photo_retention_days": 0,          # 0 = navždy
    # overlay
    "location_text": "",
    "ov_enabled": True,
    "ov_speed": True,
    "ov_time": True,
    "ov_location": True,
    "ov_direction": False,
    "ov_sign": True,
    "ov_text_pos": "bottom-left",
    "ov_sign_pos": "top-right",
    "ov_scale": 100,
    "ov_bg_opacity": 55,
    "ov_highlight": True,               # rychlost nad limitem červeně
    "sign_custom": False,
    # GDPR / anonymizace osob
    "anon_enabled": True,
    "anon_mode": "black",               # black | pixelate | blur
    "anon_threshold": 0.30,             # min. jistota detekce osoby
    "anon_padding": 15,                 # % zvětšení boxu okolo osoby
    "anon_block": 14,                   # velikost kostičky v px
    "overlay_on_gdpr": True,            # overlay se kreslí do GDPR verze
}


def conn() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        c = sqlite3.connect(DB_PATH, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        _local.c = c
    return c


def init():
    for d in (DATA_DIR, SNAP_DIR, CACHE_DIR, THUMB_DIR):
        os.makedirs(d, exist_ok=True)
    c = conn()
    c.executescript(SCHEMA)
    cols = {r["name"] for r in c.execute("PRAGMA table_info(passes)")}
    for col, typ in (("photo_gdpr", "TEXT"), ("persons", "INTEGER"), ("ts_end", "REAL"), ("group_id", "INTEGER"),
                     ("path", "TEXT"), ("radar_raw", "REAL"), ("radar_n", "INTEGER")):
        if col not in cols:
            c.execute(f"ALTER TABLE passes ADD COLUMN {col} {typ}")
    c.execute("UPDATE passes SET group_id = id WHERE group_id IS NULL")   # stará data: každé měření = vlastní průjezd
    # rozsah rychlostí se dnes vyhodnocuje až při čtení (podle zvoleného zdroje) – zrušit staré automatické vyřazení
    c.execute("UPDATE passes SET excluded = 0, note = NULL WHERE note LIKE 'automaticky:%'")
    c.execute("CREATE INDEX IF NOT EXISTS ix_passes_group ON passes(group_id)")
    c.commit()


def get_settings() -> dict:
    s = dict(DEFAULTS)
    for row in conn().execute("SELECT key, value FROM settings"):
        if row["key"] in DEFAULTS:
            s[row["key"]] = json.loads(row["value"])
    return s


def save_settings(values: dict):
    c = conn()
    for k, v in values.items():
        if k in DEFAULTS:
            c.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, json.dumps(v)),
            )
    c.commit()
    clear_cache()


def clear_cache():
    for f in os.listdir(CACHE_DIR):
        try:
            os.remove(os.path.join(CACHE_DIR, f))
        except OSError:
            pass
