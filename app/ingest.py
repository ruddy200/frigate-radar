"""Poslouchá Frigate přes MQTT a ukládá průjezdy + snapshoty."""
import json
import logging
import math
import os
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import io

import httpx
import paho.mqtt.client as mqtt
from PIL import Image

from . import anonymize, db, groups, speedcalc

log = logging.getLogger("ingest")

MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER") or None
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD") or None
MQTT_TOPIC_PREFIX = os.environ.get("MQTT_TOPIC_PREFIX", "frigate")
FRIGATE_URL = os.environ.get("FRIGATE_URL", "http://frigate:5000").rstrip("/")
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Prague"))


def local_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S")


def detect_direction(obj: dict):
    """Směr jízdy: z path_data (první a poslední bod), jinak z velocity_angle."""
    path = obj.get("path_data") or []
    try:
        if len(path) >= 2:
            x0, x1 = path[0][0][0], path[-1][0][0]
            if abs(x1 - x0) > 0.02:
                return "L2R" if x1 > x0 else "R2L"
    except (TypeError, IndexError):
        pass
    angle = obj.get("velocity_angle")
    if angle is not None:
        try:
            return "L2R" if math.cos(math.radians(float(angle))) >= 0 else "R2L"
        except (TypeError, ValueError):
            pass
    return None


class Ingestor:
    def __init__(self):
        self.max_seen: dict[str, tuple[float, float]] = {}   # event_id -> (max rychlost, čas)
        self.lock = threading.Lock()
        self.connected = False
        self.last_message = None
        self.http = httpx.Client(timeout=15)

    # ---------- MQTT ----------
    def start(self):
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="frigate-radar")
        if MQTT_USER:
            client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=2, max_delay=60)

        def run():
            while True:
                try:
                    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
                    client.loop_forever(retry_first_connection=True)
                except Exception as e:  # noqa: BLE001
                    log.warning("MQTT: %s, zkusím znovu za 10 s", e)
                    time.sleep(10)

        threading.Thread(target=run, daemon=True, name="mqtt").start()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        log.info("MQTT připojeno (%s), odebírám %s/events", reason_code, MQTT_TOPIC_PREFIX)
        self.connected = True
        client.subscribe(f"{MQTT_TOPIC_PREFIX}/events")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False
        log.warning("MQTT odpojeno (%s)", reason_code)

    def _on_message(self, client, userdata, msg):
        try:
            self.handle(json.loads(msg.payload))
        except Exception:  # noqa: BLE001
            log.exception("Chyba při zpracování zprávy")

    # ---------- logika ----------
    def handle(self, payload: dict):
        self.last_message = time.time()
        typ = payload.get("type")
        obj = payload.get("after") or {}
        eid = obj.get("id")
        if not eid:
            return
        s = db.get_settings()
        labels = {x.strip() for x in s["labels"].split(",") if x.strip()}
        cams = groups.cameras(s)
        if cams and obj.get("camera") not in cams:
            return
        if labels and obj.get("label") not in labels:
            return

        now = time.time()
        cur = obj.get("current_estimated_speed") or 0
        with self.lock:
            if cur:
                prev = self.max_seen.get(eid, (0, now))[0]
                self.max_seen[eid] = (max(prev, float(cur)), now)
            if typ != "end":
                self._prune(now)
                return
            seen_max = self.max_seen.pop(eid, (None, 0))[0]

        zones = obj.get("entered_zones") or []
        if s["zone"] and s["zone"] not in zones:
            return
        if obj.get("false_positive"):
            return

        avg = obj.get("average_estimated_speed") or None
        vmax = obj.get("max_estimated_speed") or seen_max or None
        ts = float(obj.get("start_time") or now)
        ts_end = float(obj.get("end_time") or now)

        excluded, note = 0, None   # rozsah rychlostí se kontroluje až při čtení (podle zdroje rychlosti)
        path = speedcalc.parse_path(obj.get("path_data"))
        rs = speedcalc.raw_speed(path, zone_ranges().get(obj.get("camera")))

        c = db.conn()
        cur_ = c.execute(
            "INSERT OR IGNORE INTO passes(event_id, camera, label, ts, ts_end, ts_local, speed_avg, speed_max, "
            "direction, score, excluded, note, path, radar_raw, radar_n) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, obj.get("camera"), obj.get("label"), ts, ts_end, local_str(ts), avg, vmax,
             detect_direction(obj), obj.get("top_score") or obj.get("score"), excluded, note,
             speedcalc.to_json(path) if path else None, rs["raw"] if rs else None, rs["n"] if rs else None),
        )
        c.commit()
        if cur_.rowcount:
            gid = groups.assign_group(cur_.lastrowid, s)
            log.info("Průjezd %s %s %s %.1f km/h%s", eid, obj.get("camera"), obj.get("label"), avg or 0,
                     f" (spárováno s #{gid})" if gid != cur_.lastrowid else "")
            threading.Thread(target=self.fetch_snapshot, args=(eid, ts, s["snapshot_crop"]),
                             daemon=True).start()

    def _prune(self, now: float):
        stale = [k for k, (_, t) in self.max_seen.items() if now - t > 3600]
        for k in stale:
            del self.max_seen[k]

    def fetch_snapshot(self, eid: str, ts: float, crop: bool):
        anonymize.low_priority(int(os.environ.get("RADAR_NICE", "10")))
        time.sleep(3)   # nechat Frigate dokončit událost, ať se nepereme o procesor ve stejnou chvíli
        day = datetime.fromtimestamp(ts, TZ).strftime("%Y/%m/%d")
        rel = f"{day}/{eid}.jpg"
        path = os.path.join(db.SNAP_DIR, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Čistá kopie (bez rámečku a časového razítka, i když je má Frigate zapnuté),
        # záloha = běžný snapshot.jpg. Pořadí se liší podle verze Frigate.
        base = f"{FRIGATE_URL}/api/events/{eid}"
        snap = (f"{base}/snapshot.jpg", {"bbox": 0, "timestamp": 0, "crop": int(bool(crop)), "quality": 90})
        sources = [snap] if crop else [(f"{base}/snapshot-clean.webp", {}), (f"{base}/snapshot-clean.png", {}), snap]
        for attempt in range(6):
            try:
                data = None
                for url, params in sources:
                    r = self.http.get(url, params=params)
                    if r.status_code == 200 and r.content:
                        data = r.content
                        break
                    log.debug("snapshot %s: %s HTTP %s", eid, url.rsplit("/", 1)[-1], r.status_code)
                if data:
                    if not data.startswith(b"\xff\xd8"):   # webp/png -> jpeg
                        img = Image.open(io.BytesIO(data)).convert("RGB")
                        buf = io.BytesIO()
                        img.save(buf, "JPEG", quality=90)
                        data = buf.getvalue()
                    with open(path, "wb") as f:
                        f.write(data)
                    c = db.conn()
                    c.execute("UPDATE passes SET photo = ? WHERE event_id = ?", (rel, eid))
                    c.commit()
                    groups.bump()
                    row = c.execute("SELECT id FROM passes WHERE event_id = ?", (eid,)).fetchone()
                    if row:
                        anonymize.enqueue(row["id"])
                    return
            except httpx.HTTPError as e:
                log.debug("snapshot %s: %s", eid, e)
            time.sleep(2 + attempt * 2)
        log.warning("Snapshot pro %s se nepodařilo stáhnout", eid)


def cleanup_loop():
    """Jednou za hodinu smaže fotky starší než nastavená retence (záznamy v DB zůstávají)."""
    while True:
        try:
            days = int(db.get_settings()["photo_retention_days"] or 0)
            if days > 0:
                limit = time.time() - days * 86400
                c = db.conn()
                rows = c.execute(
                    "SELECT id, photo FROM passes WHERE photo IS NOT NULL AND ts < ?", (limit,)
                ).fetchall()
                for r in rows:
                    for p in (os.path.join(db.SNAP_DIR, r["photo"]),
                              os.path.join(db.SNAP_DIR, anonymize.gdpr_rel(r["photo"])),
                              os.path.join(db.CACHE_DIR, f"{r['id']}.jpg"),
                              os.path.join(db.THUMB_DIR, f"{r['id']}.jpg")):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
                    c.execute("UPDATE passes SET photo = NULL, photo_gdpr = NULL WHERE id = ?", (r["id"],))
                c.commit()
                if rows:
                    groups.bump()
                    log.info("Retence: smazáno %d fotek", len(rows))
        except Exception:  # noqa: BLE001
            log.exception("cleanup")
        time.sleep(3600)


def backfill_paths(days: int = 14):
    """Doplní dráhu a rychlost radaru u starších měření (z Frigate API), aby šlo hned kalibrovat."""
    time.sleep(20)
    c = db.conn()
    rows = c.execute("SELECT id, event_id, camera FROM passes WHERE path IS NULL AND ts > ? ORDER BY ts DESC",
                     (time.time() - days * 86400,)).fetchall()
    if not rows:
        return
    log.info("Doplňuji dráhy z Frigate pro %d měření", len(rows))
    http = httpx.Client(timeout=10)
    done = 0
    for r in rows:
        try:
            resp = http.get(f"{FRIGATE_URL}/api/events/{r['event_id']}")
            if resp.status_code != 200:
                c.execute("UPDATE passes SET path = '[]' WHERE id = ?", (r["id"],))   # už neexistuje, nezkoušet znovu
                continue
            path = speedcalc.parse_path((resp.json().get("data") or {}).get("path_data"))
            rs = speedcalc.raw_speed(path, zone_ranges().get(r["camera"]))
            c.execute("UPDATE passes SET path = ?, radar_raw = ?, radar_n = ? WHERE id = ?",
                      (speedcalc.to_json(path), rs["raw"] if rs else None, rs["n"] if rs else None, r["id"]))
            done += 1
        except Exception:  # noqa: BLE001
            log.debug("backfill %s selhal", r["event_id"], exc_info=True)
        if done % 20 == 0:
            c.commit()
        time.sleep(0.2)
    c.commit()
    groups.bump()
    log.info("Dráhy doplněny u %d měření", done)


# ---------- rozsah zóny „silnice“ z Frigate (pro výpočet radaru) ----------
_zones = {"t": 0.0, "ranges": {}}
RADAR_ALGO_VERSION = 2   # zvýšit při změně výpočtu → po startu se rychlost radaru přepočítá u všech měření
ZONE_SIG_PATH = os.path.join(db.DATA_DIR, "zone_ranges.json")


def _coords(z) -> list:
    raw = z.get("coordinates")
    if isinstance(raw, list):
        raw = ",".join(str(v) for v in raw)
    return [float(v) for v in str(raw or "").replace(" ", "").split(",") if v]


def zone_ranges(force: bool = False) -> dict:
    """{kamera: (xmin, xmax)} zóny pro měření rychlosti, načtené z Frigate /api/config (10 min v paměti)."""
    if not force and time.time() - _zones["t"] < 600:
        return _zones["ranges"]
    try:
        cfg = httpx.get(f"{FRIGATE_URL}/api/config", timeout=10).json()
        zname = db.get_settings()["zone"]
        out = {}
        for cam, cc in (cfg.get("cameras") or {}).items():
            z = (cc.get("zones") or {}).get(zname)
            if not z:
                continue
            vals = _coords(z)
            xs = vals[0::2]
            if not xs:
                continue
            if max(xs) > 1.5:   # souřadnice v pixelech
                w = float((cc.get("detect") or {}).get("width") or 1)
                xs = [x / w for x in xs]
            out[cam] = (round(min(xs), 4), round(max(xs), 4))
        _zones.update(t=time.time(), ranges=out)
    except Exception as e:  # noqa: BLE001
        log.debug("Frigate config nedostupný: %s", e)
        _zones["t"] = time.time() - 540   # zkusit znovu za minutu
    return _zones["ranges"]


def recompute_radar(force: bool = False) -> int:
    """Přepočítá rychlost radaru u všech měření s dráhou, pokud se změnila zóna ve Frigate."""
    ranges = zone_ranges(force=True)
    if not ranges:
        return 0
    sig = json.dumps({"v": RADAR_ALGO_VERSION, "zones": ranges}, sort_keys=True)
    try:
        old = open(ZONE_SIG_PATH).read()
    except OSError:
        old = ""
    if sig == old and not force:
        return 0
    c = db.conn()
    rows = c.execute("SELECT id, camera, path FROM passes WHERE path IS NOT NULL AND path != '[]'").fetchall()
    for r in rows:
        rs = speedcalc.raw_speed(speedcalc.from_json(r["path"]), ranges.get(r["camera"]))
        c.execute("UPDATE passes SET radar_raw = ?, radar_n = ? WHERE id = ?",
                  (rs["raw"] if rs else None, rs["n"] if rs else None, r["id"]))
    c.commit()
    with open(ZONE_SIG_PATH, "w") as fh:
        fh.write(sig)
    groups.bump()
    log.info("Rychlost radaru přepočítána u %d měření (zóny: %s)", len(rows), sig)
    return len(rows)


def zone_watch_loop():
    """Po startu a pak každých 10 minut: doplnit dráhy a při změně zóny ve Frigate přepočítat radar."""
    anonymize.low_priority(int(os.environ.get("RADAR_NICE", "10")))
    time.sleep(15)
    backfill_paths()
    while True:
        try:
            recompute_radar()
        except Exception:  # noqa: BLE001
            log.exception("recompute_radar")
        time.sleep(600)
