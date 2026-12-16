"""Seskupení měření z více kamer do jednoho průjezdu (auta).

Každá událost z Frigate = jeden řádek v `passes` (měření jedné kamery).
Měření stejného auta z různých kamer sdílí `group_id` (= id prvního měření).
Statistiky, seznam i export pracují se skupinami, takže každé auto se počítá jednou.
"""
import json
import os
import re
import threading
import time
from datetime import date, timedelta

from . import db


# ---------- mezipaměť ----------
# Výsledky load() se drží v paměti, dokud se data nezmění (bump()). Na slabém serveru
# to šetří opakované skládání skupin při každém načtení stránky.
_version = 0
_cache: dict = {}
_lock = threading.Lock()


def bump():
    global _version
    with _lock:
        _version += 1
        _cache.clear()


def _cached(key, fn, ttl=None):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and (ttl is None or now - hit[1] < ttl) and (ttl is not None or hit[2] == _version):
            return hit[0]
    val = fn()
    with _lock:
        if len(_cache) > 32:
            _cache.clear()
        _cache[key] = (val, now, _version)
    return val


# ---------- kalibrace ----------
def parse_cal(text: str) -> dict:
    """'cam2hq=0.86, cam1hq=1.02' -> {'cam2hq': 0.86, 'cam1hq': 1.02}"""
    out = {}
    for part in re.split(r"[,;\n]+", text or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                out[k.strip()] = float(v.strip().replace(",", "."))
            except ValueError:
                pass
    return out


def cal_for(camera: str, s: dict, direction: str = None) -> float:
    """Koeficient pro rychlost z Frigate: 'kamera:SMĚR' > 'kamera' > globální."""
    cal = parse_cal(s.get("cam_calibration", ""))
    if direction and f"{camera}:{direction}" in cal:
        return cal[f"{camera}:{direction}"]
    return cal.get(camera or "", float(s["calibration"]))


def radar_k_for(camera: str, s: dict, direction: str = None):
    """Kalibrace radaru: km/h na 1 šířku obrazu za sekundu. None = kamera ještě není zkalibrovaná.
    Každý směr jede v jiném pruhu (jinak daleko od kamery) → přednost má 'kamera:SMĚR', pak 'kamera'."""
    cal = parse_cal(s.get("radar_scale", ""))
    if direction and f"{camera}:{direction}" in cal:
        return cal[f"{camera}:{direction}"]
    return cal.get(camera or "")


def source_for(camera: str, s: dict) -> str:
    """Zdroj rychlosti pro kameru: přepínač v rozhraní (_src) > nastavení kamery > výchozí."""
    if s.get("_src") in ("frigate", "radar"):
        return s["_src"]
    per = {}
    for part in re.split(r"[,;\n]+", s.get("speed_source_cam", "") or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            per[k.strip()] = v.strip().lower()
    src = per.get(camera or "", s.get("speed_source") or "frigate")
    return src if src in ("frigate", "radar") else "frigate"


def recording_links(m: dict, s: dict) -> dict:
    """Odkazy na záznam průjezdu ve Frigate (klip mp4, časová osa Review, detail objektu v Explore)."""
    from urllib.parse import quote
    base = (s.get("frigate_public_url") or "").strip().rstrip("/")
    if not base:
        return {}
    rec_map = {}
    for part in re.split(r"[,;\n]+", s.get("recording_cameras") or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            rec_map[k.strip()] = v.strip()
    cam = m["camera"]
    rec_cam = rec_map.get(cam) or (cam[:-2] + "lq" if cam.endswith("hq") else cam)
    start = int(m["ts"] - float(s.get("clip_before") or 5))
    end = int((m.get("ts_end") or m["ts"]) + float(s.get("clip_after") or 3))
    return {
        "camera": rec_cam,
        "clip": f"{base}/api/{rec_cam}/start/{start}/end/{end}/clip.mp4",
        # Frigate: /review?timestamp=<kamera>_<unix s> otevře historii (časovou osu) kamery v daném čase
        "review": f"{base}/review?timestamp={quote(rec_cam)}_{start}",
        "explore": f"{base}/explore?event_id={quote(m['event_id'])}",
    }


def cameras(s: dict) -> list:
    return [c.strip() for c in (s.get("camera") or "").split(",") if c.strip()]


# ---------- párování při příjmu ----------
def assign_group(pid: int, s: dict):
    """Najde měření stejného auta z jiné kamery a přidá k němu nové měření."""
    c = db.conn()
    row = c.execute("SELECT * FROM passes WHERE id = ?", (pid,)).fetchone()
    window = float(s.get("group_window") or 0)
    gid = pid
    if window > 0 and row:
        mid = (row["ts"] + (row["ts_end"] or row["ts"])) / 2
        cand = c.execute(
            """
            SELECT p.group_id, ABS((p.ts + COALESCE(p.ts_end, p.ts)) / 2 - :mid) AS d
            FROM passes p
            WHERE p.id != :id AND p.camera != :cam AND p.group_id IS NOT NULL
              AND p.ts BETWEEN :mid - :w - 120 AND :mid + :w
              AND ABS((p.ts + COALESCE(p.ts_end, p.ts)) / 2 - :mid) <= :w
              AND (:dir IS NULL OR p.direction IS NULL OR p.direction = :dir)
              AND NOT EXISTS (SELECT 1 FROM passes q WHERE q.group_id = p.group_id AND q.camera = :cam)
            ORDER BY d LIMIT 1
            """,
            {"id": pid, "cam": row["camera"], "mid": mid, "w": window, "dir": row["direction"]},
        ).fetchone()
        if cand:
            gid = cand["group_id"]
    c.execute("UPDATE passes SET group_id = ? WHERE id = ?", (gid, pid))
    c.commit()
    bump()
    if gid != pid:
        invalidate(gid)
    return gid


def invalidate(gid: int):
    """Smaže cachované fotky s overlayem celé skupiny (změnila se kombinovaná rychlost)."""
    for (mid,) in db.conn().execute("SELECT id FROM passes WHERE group_id = ?", (gid,)):
        try:
            os.remove(os.path.join(db.CACHE_DIR, f"{mid}.jpg"))
        except OSError:
            pass


# ---------- skládání skupin ----------
def _member(row, s) -> dict:
    m = dict(row)
    path = m.pop("path", None)   # dráha je velká, v seznamech není potřeba
    m["has_path"] = bool(path and path != "[]")
    cal = cal_for(m["camera"], s, m.get("direction"))
    k = radar_k_for(m["camera"], s, m.get("direction"))
    m["cal"] = cal
    m["radar_k"] = k
    m["speed_frigate"] = m["speed_avg"] * cal if m["speed_avg"] is not None else None
    m["speed_radar"] = m["radar_raw"] * k if (m.get("radar_raw") and k) else None
    m["src"] = source_for(m["camera"], s)
    m["speed"] = m["speed_" + m["src"]]
    m["speed_max_cal"] = m["speed_max"] * cal if (m["speed_max"] is not None and m["src"] == "frigate") else None
    lo, hi = float(s["min_speed"]), float(s["max_speed"])
    m["out_of_range"] = m["speed"] is not None and not (lo <= m["speed"] <= hi)
    return m


def build(rows, s) -> list:
    """Řádky (měření) -> seznam skupin (aut), seřazený podle času."""
    by_gid: dict = {}
    for r in rows:
        m = _member(r, s)
        by_gid.setdefault(m["group_id"] or m["id"], []).append(m)

    prefer = (s.get("prefer_camera") or "").strip()
    photo_cam = (s.get("photo_camera") or "").strip()
    limit = float(s["speed_limit"])
    labels_dir = {"L2R": s["dir_l2r"], "R2L": s["dir_r2l"]}
    out = []
    for gid, ms in by_gid.items():
        ms.sort(key=lambda m: m["ts"])
        valid = [m for m in ms if not m["excluded"] and m["speed"] is not None and not m["out_of_range"]]
        speed = None
        if valid:
            pref = [m for m in valid if m["camera"] == prefer]
            speed = pref[0]["speed"] if pref else sum(m["speed"] for m in valid) / len(valid)
        maxes = [m["speed_max_cal"] for m in valid if m["speed_max_cal"] is not None]
        first = ms[0]
        with_photo = [m for m in ms if m["photo"]]
        photo_m = next((m for m in with_photo if m["camera"] == photo_cam), with_photo[0] if with_photo else None)
        direction = next((m["direction"] for m in ms if m["direction"]), None)
        label = next((m["label"] for m in ms if m["label"] == "car"), first["label"])
        g = {
            "id": gid,
            "ts": first["ts"],
            "ts_local": first["ts_local"],
            "label": label,
            "direction": direction,
            "direction_label": labels_dir.get(direction, ""),
            "speed": speed,
            "speed_max_cal": max(maxes) if maxes else None,
            "excluded": 1 if all(m["excluded"] for m in ms) else 0,
            "members": ms,
            "cameras": [m["camera"] for m in ms],
            "photo": photo_m["photo"] if photo_m else None,
            "photo_id": photo_m["id"] if photo_m else None,
            "persons": photo_m["persons"] if photo_m else None,
            "note": "; ".join(m["note"] for m in ms if m["note"]) or None,
        }
        g["over"] = speed is not None and speed > limit
        out.append(g)
    out.sort(key=lambda g: g["ts"])
    return out


def load(f: dict, s: dict) -> list:
    """Skupiny podle filtru (z mezipaměti, dokud se data nezmění)."""
    key = ("load", json.dumps(f, sort_keys=True, default=str), json.dumps(s, sort_keys=True, default=str))
    return [dict(g) for g in _cached(key, lambda: _load(f, s))]


def load_slow_ok(f: dict, s: dict, ttl=600) -> list:
    """Jako load(), ale smí být až `ttl` sekund staré – pro drahé souhrny (např. Celkem)."""
    key = ("slow", json.dumps(f, sort_keys=True, default=str), json.dumps(s, sort_keys=True, default=str))
    return _cached(key, lambda: _load(f, s), ttl=ttl)


def _load(f: dict, s: dict) -> list:
    """Skupiny podle filtru. Datum se bere podle prvního měření ve skupině."""
    where, params = [], []
    if f.get("date_from"):
        where.append("ts_local >= date(?, '-1 day')")
        params.append(f["date_from"])
    if f.get("date_to"):
        where.append("ts_local < date(?, '+2 day')")
        params.append(f["date_to"])
    sql = "SELECT * FROM passes" + (" WHERE " + " AND ".join(where) if where else "")
    gs = build(db.conn().execute(sql, params).fetchall(), s)

    def keep(g):
        d = g["ts_local"][:10]
        if f.get("date_from") and d < f["date_from"]:
            return False
        if f.get("date_to") and d > f["date_to"]:
            return False
        if not f.get("include_excluded") and g["excluded"]:
            return False
        if f.get("label") and g["label"] != f["label"]:
            return False
        if f.get("direction") and g["direction"] != f["direction"]:
            return False
        if f.get("camera") and f["camera"] not in g["cameras"]:
            return False
        sp = g["speed"]
        if f.get("min_speed") not in (None, "") and (sp is None or sp < float(f["min_speed"])):
            return False
        if f.get("max_speed") not in (None, "") and (sp is None or sp > float(f["max_speed"])):
            return False
        if f.get("over_limit") and not g["over"]:
            return False
        return True

    return [g for g in gs if keep(g)]


def get(pid: int, s: dict):
    """Skupina, do které patří měření pid."""
    c = db.conn()
    row = c.execute("SELECT group_id FROM passes WHERE id = ?", (pid,)).fetchone()
    if not row:
        return None
    gid = row["group_id"] or pid
    rows = c.execute("SELECT * FROM passes WHERE group_id = ? OR id = ?", (gid, gid)).fetchall()
    gs = build(rows, s)
    return gs[0] if gs else None


def default_range(days=29):
    return (date.today() - timedelta(days=days)).isoformat(), date.today().isoformat()


# ---------- srovnání kamer / kalibrace ----------
def ref_camera(s: dict, known: list = None):
    """Referenční kamera (ověřená GPS): preferovaná, jinak první v nastavení, jinak první v datech."""
    if (s.get("prefer_camera") or "").strip():
        return s["prefer_camera"].strip()
    cams = cameras(s) or known or []
    return cams[0] if cams else None


def per_camera(g: dict, key: str = "speed") -> dict:
    """{kamera: rychlost} pro nevyřazená měření skupiny (key: speed | speed_frigate | speed_radar)."""
    lo_hi = lambda m: not m["out_of_range"] if key == "speed" else True  # noqa: E731
    return {m["camera"]: m[key] for m in g["members"]
            if not m["excluded"] and m.get(key) is not None and lo_hi(m)}


def calibration_report(gs: list, s: dict, ref: str) -> list:
    """Pro každou ne-referenční kameru: kolik spárovaných průjezdů, medián poměru ref/kamera
    (celkem i po směrech) a navržený koeficient = současný × medián."""
    from statistics import median
    pairs: dict = {}
    for g in gs:
        sp = per_camera(g)                       # referenční kamera: zvolená (důvěryhodná) rychlost
        fr = per_camera(g, "speed_frigate")      # ostatní kamery: rychlost z Frigate (tu koeficient opravuje)
        if ref not in sp:
            continue
        for cam, v in fr.items():
            if cam == ref or not v:
                continue
            pairs.setdefault(cam, []).append((g["direction"], sp[ref] / v, v - sp[ref]))
    configured = cameras(s)
    out = []
    for cam, items in sorted(pairs.items()):
        if configured and cam not in configured:
            continue
        ratios = [r for _, r, _ in items]
        by_dir = {}
        for d in ("L2R", "R2L"):
            rs = [r for dd, r, _ in items if dd == d]
            if rs:
                by_dir[d] = {"n": len(rs), "ratio": median(rs)}
        ratio = median(ratios)
        cur = cal_for(cam, s)
        out.append({
            "camera": cam, "n": len(items), "ratio": ratio,
            "delta": median([dlt for _, _, dlt in items]),   # medián rozdílu kamera − ref (km/h)
            "by_dir": by_dir, "current": cur, "suggested": round(cur * ratio, 3),
            # rozdíl mezi směry > 10 % = zóna pravděpodobně neleží v rovině silnice
            "dir_warning": len(by_dir) == 2 and abs(by_dir["L2R"]["ratio"] - by_dir["R2L"]["ratio"]) > 0.1 * ratio,
        })
    return out


def radar_report(gs: list, s: dict, ref: str) -> list:
    """Návrh koeficientu radaru pro každou kameru:
    - z Frigate téže kamery (když Frigate na ní měří dobře, typicky referenční kamera),
    - ze spárovaných průjezdů s referenční kamerou (její zvolená rychlost / surová rychlost radaru)."""
    from statistics import median
    lo, hi = float(s["min_speed"]), float(s["max_speed"])
    same, cross = {}, {}
    for g in gs:
        ref_m = next((m for m in g["members"] if m["camera"] == ref and not m["excluded"]
                      and m["speed"] is not None and not m["out_of_range"]), None)
        for m in g["members"]:
            if m["excluded"] or not m.get("radar_raw"):
                continue
            key = (m["camera"], m["direction"] or "")
            if m["speed_frigate"] is not None and lo <= m["speed_frigate"] <= hi:
                same.setdefault(key, []).append(m["speed_frigate"] / m["radar_raw"])
            if ref_m and m["camera"] != ref:
                cross.setdefault(key, []).append(ref_m["speed"] / m["radar_raw"])
    cams = cameras(s) or sorted({c for c, _ in set(same) | set(cross)})
    out = []
    for cam, d in [(c, d) for c in cams for d in ("L2R", "R2L")]:
        key = (cam, d)
        r = {"camera": cam, "direction": d, "key": f"{cam}:{d}",
             "current": radar_k_for(cam, s, d), "source": source_for(cam, {**s, "_src": None})}
        if same.get(key):
            r["from_frigate"] = {"n": len(same[key]), "k": round(median(same[key]), 1)}
        if cross.get(key):
            r["from_ref"] = {"n": len(cross[key]), "k": round(median(cross[key]), 1)}
        if r.get("from_frigate") and r.get("from_ref"):
            a_, b_ = r["from_frigate"]["k"], r["from_ref"]["k"]
            r["mismatch"] = abs(a_ - b_) > 0.15 * b_    # Frigate na téhle kameře nesedí s referencí
        out.append(r)
    return out
