import base64
import csv
import io
import logging
import os
import secrets
import tempfile
import threading
import zipfile
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image

from . import anonymize, db, groups, overlay, stats, storage
from .ingest import Ingestor, cleanup_loop

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

logging.getLogger("httpx").setLevel(logging.WARNING)
BASE = os.path.dirname(__file__)
WEB_USER = os.environ.get("WEB_USER", "admin")
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "")
PAGE_SIZE = 48

app = FastAPI(title="Frigate Radar", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")
tpl = Jinja2Templates(directory=os.path.join(BASE, "templates"))


def _asset_version() -> str:
    """Otisk statických souborů – mění adresu stylů při každé změně (obejde cache Cloudflare i prohlížeče)."""
    import hashlib
    h = hashlib.sha1()
    static = os.path.join(BASE, "static")
    for name in sorted(os.listdir(static)):
        with open(os.path.join(static, name), "rb") as fh:
            h.update(fh.read())
    return h.hexdigest()[:10]


tpl.env.globals["asset_v"] = _asset_version()
ingestor = Ingestor()


def fmt(v, digits=0):
    return "–" if v is None else f"{v:.{digits}f}"


tpl.env.filters["n"] = fmt
tpl.env.filters["czdt"] = lambda s: overlay.fmt_time(s) if s else ""
tpl.env.filters["czshort"] = lambda s: f"{int(s[8:10])}. {int(s[5:7])}. {s[11:16]}" if s else ""
tpl.env.filters["czdate"] = lambda s: f"{int(s[8:10])}. {int(s[5:7])}. {s[:4]}" if s else ""
tpl.env.filters["bytes"] = storage.human
tpl.env.filters["thousands"] = lambda v: f"{v:,}".replace(",", "\u00a0") if isinstance(v, int) else v


@app.on_event("startup")
def startup():
    db.init()
    if os.environ.get("MQTT_DISABLED") != "1":
        ingestor.start()
    threading.Thread(target=cleanup_loop, daemon=True, name="cleanup").start()
    threading.Thread(target=anonymize.worker, daemon=True, name="anon").start()
    if os.environ.get("MQTT_DISABLED") != "1":
        from .ingest import zone_watch_loop
        threading.Thread(target=zone_watch_loop, daemon=True, name="zones").start()
    # dořešit fotky, které ještě nemají GDPR verzi (např. po restartu)
    for r in db.conn().execute("SELECT id FROM passes WHERE photo IS NOT NULL AND persons IS NULL"):
        anonymize.enqueue(r[0])


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if WEB_PASSWORD and request.url.path != "/health":
        ok = False
        h = request.headers.get("authorization", "")
        if h.startswith("Basic "):
            try:
                u, _, p = base64.b64decode(h[6:]).decode().partition(":")
                ok = secrets.compare_digest(u, WEB_USER) and secrets.compare_digest(p, WEB_PASSWORD)
            except Exception:  # noqa: BLE001
                ok = False
        if not ok:
            return Response("Přihlášení vyžadováno", 401,
                            {"WWW-Authenticate": 'Basic realm="frigate-radar"'})
    return await call_next(request)


# ---------- pomocné ----------
SRC_MODES = ("auto", "frigate", "radar")


def settings_for(request: Request) -> dict:
    """Nastavení + dočasný přepínač zdroje rychlosti z rozhraní (cookie 'src')."""
    s = db.get_settings()
    src = request.cookies.get("src")
    if src in ("frigate", "radar"):
        s["_src"] = src
    return s

def enrich(row, s) -> dict:
    """Jedno měření (řádek) – kalibrovaná rychlost podle kamery."""
    p = dict(row)
    cal = groups.cal_for(p.get("camera"), s, p.get("direction"))
    p["speed"] = p["speed_avg"] * cal if p["speed_avg"] is not None else None
    p["speed_max_cal"] = p["speed_max"] * cal if p["speed_max"] is not None else None
    p["direction_label"] = {"L2R": s["dir_l2r"], "R2L": s["dir_r2l"]}.get(p["direction"], "")
    p["over"] = p["speed"] is not None and p["speed"] > float(s["speed_limit"])
    return p


def filters_from(request: Request, s: dict) -> dict:
    q = request.query_params
    return {
        "date_from": q.get("date_from", ""),
        "date_to": q.get("date_to", ""),
        "label": q.get("label", ""),
        "direction": q.get("direction", ""),
        "camera": q.get("camera", ""),
        "min_speed": q.get("min_speed", ""),
        "max_speed": q.get("max_speed", ""),
        "over_limit": q.get("over_limit", ""),
        "include_excluded": q.get("include_excluded", ""),
        "limit": s["speed_limit"],
    }


def qs(f: dict, **extra) -> str:
    d = {k: v for k, v in f.items() if v not in ("", None) and k != "limit"}
    d.update({k: v for k, v in extra.items() if v not in ("", None)})
    return urlencode(d)


def get_pass(pid: int):
    row = db.conn().execute("SELECT * FROM passes WHERE id = ?", (pid,)).fetchone()
    if not row:
        raise HTTPException(404, "Průjezd nenalezen")
    return row


def get_group(pid: int, s: dict):
    g = groups.get(pid, s)
    if not g:
        raise HTTPException(404, "Průjezd nenalezen")
    return g


def labels_in_db():
    return [r[0] for r in db.conn().execute("SELECT DISTINCT label FROM passes ORDER BY label")]


def cameras_in_db():
    return [r[0] for r in db.conn().execute("SELECT DISTINCT camera FROM passes WHERE camera IS NOT NULL ORDER BY camera")]


def ctx(request: Request, **kw):
    s = kw.pop("s", None) or db.get_settings()
    return {"request": request, "s": s, "mqtt_ok": ingestor.connected,
            "src_mode": request.cookies.get("src") if request.cookies.get("src") in SRC_MODES else "auto",
            "mqtt_disabled": os.environ.get("MQTT_DISABLED") == "1",
            "multi_cam": len(cameras_in_db()) > 1, **kw}


def remove_files(row):
    paths = [os.path.join(db.THUMB_DIR, f"{row['id']}.jpg"), os.path.join(db.CACHE_DIR, f"{row['id']}.jpg")]
    if row["photo"]:
        paths += [os.path.join(db.SNAP_DIR, row["photo"]), os.path.join(db.SNAP_DIR, anonymize.gdpr_rel(row["photo"]))]
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass


# ---------- stránky ----------
def _shift_month(d: date, months: int) -> date:
    y, m = d.year, d.month + months
    while m < 1:
        y, m = y - 1, m + 12
    while m > 12:
        y, m = y + 1, m - 12
    import calendar
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def compare(cur: dict, prev: dict) -> dict:
    """Srovnání dvou souhrnů: změna počtu aut v % a průměrné rychlosti v km/h."""
    out = {"prev_count": prev["count"], "count_pct": None, "avg_diff": None}
    if prev["count"]:
        out["count_pct"] = (cur["count"] - prev["count"]) / prev["count"] * 100
    if cur["avg"] is not None and prev["avg"] is not None:
        out["avg_diff"] = cur["avg"] - prev["avg"]
    return out


@app.get("/")
def dashboard(request: Request):
    s = settings_for(request)
    now = datetime.now()
    today = now.date()
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")
    t = today.isoformat()
    week_from = today - timedelta(days=today.weekday())
    month_from = today.replace(day=1)
    prev_month_from = _shift_month(month_from, -1)
    last30 = today - timedelta(days=29)
    recent = groups.load({"date_from": min(last30, prev_month_from).isoformat(), "date_to": t}, s)

    def span(a: datetime, b: datetime):
        a_s, b_s = a.strftime("%Y-%m-%d %H:%M:%S"), b.strftime("%Y-%m-%d %H:%M:%S")
        return [g for g in recent if a_s <= g["ts_local"] <= b_s]

    day0 = datetime.combine(today, datetime.min.time())
    wk0 = datetime.combine(week_from, datetime.min.time())
    mo0 = datetime.combine(month_from, datetime.min.time())
    periods = {}
    for key, title, start, prev_start, prev_end, prev_label in [
        ("today", "Dnes", day0, day0 - timedelta(days=7), now - timedelta(days=7),
         f"minulý {['pondělí','úterý','středu','čtvrtek','pátek','sobotu','neděli'][today.weekday()]} do stejné hodiny"),
        ("week", "Tento týden", wk0, wk0 - timedelta(days=7), now - timedelta(days=7), "minulý týden ve stejném bodě"),
        ("month", "Tento měsíc", mo0, datetime.combine(prev_month_from, datetime.min.time()),
         datetime.combine(_shift_month(today, -1), now.time()), "minulý měsíc ve stejném bodě"),
    ]:
        cur = stats.summary(span(start, now), s)
        prev = stats.summary(span(prev_start, prev_end), s)
        periods[key] = {"title": title, "a": cur, "cmp": compare(cur, prev), "prev_label": prev_label}

    # rozpad podle směru (pro sekci „Podle směru“)
    dir_split = {}
    for key, start in (("today", day0), ("week", wk0), ("month", mo0)):
        items = span(start, now)
        dir_split[key] = {d: stats.summary([g for g in items if g["direction"] == d], s) for d in ("L2R", "R2L")}
    by_dir = lambda items, d: [g for g in items if g["direction"] == d]  # noqa: E731
    today_items = span(day0, now)
    last30_items = [g for g in recent if g["ts_local"][:10] >= last30.isoformat()]
    dir_charts = {
        "hourly": {d: stats.grouped(by_dir(today_items, d), s, "hour") for d in ("L2R", "R2L")},
        "daily": {d: stats.grouped(by_dir(last30_items, d), s, "day") for d in ("L2R", "R2L")},
        "days": [lbl for lbl in [r["label"] for r in stats.grouped(last30_items, s, "day")]],
        "day_keys": [r["key"] for r in stats.grouped(last30_items, s, "day")],
    }

    all_groups = groups.load_slow_ok({}, s)
    total = stats.summary(all_groups, s)
    first_day = all_groups[0]["ts_local"][:10] if all_groups else None
    daily = stats.grouped([g for g in recent if g["ts_local"][:10] >= last30.isoformat()], s, "day")
    hourly = stats.grouped(span(day0, now), s, "hour")
    latest = list(reversed(recent))[:12]
    fastest = sorted([g for g in span(wk0, now) if g["speed"] is not None], key=lambda g: -g["speed"])[:5]
    return tpl.TemplateResponse("dashboard.html", ctx(
        request, s=s, periods=periods, total=total, first_day=first_day, daily=daily, hourly=hourly,
        dir_split=dir_split, dir_charts=dir_charts,
        latest=latest, fastest=fastest, now_hour=now.hour, today=t))


@app.get("/passes")
def passes(request: Request, page: int = 1):
    s = settings_for(request)
    f = filters_from(request, s)
    sort = request.query_params.get("sort", "new")
    gs = groups.load(f, s)
    summary = stats.summary(gs, s)
    nospeed = lambda g: g["speed"] is None  # noqa: E731
    if sort == "old":
        gs.sort(key=lambda g: g["ts"])
    elif sort == "fast":
        gs.sort(key=lambda g: (nospeed(g), -(g["speed"] or 0)))
    elif sort == "slow":
        gs.sort(key=lambda g: (nospeed(g), g["speed"] or 0))
    else:
        gs.sort(key=lambda g: -g["ts"])
    view = "table" if request.query_params.get("view") == "table" else "grid"
    size = 100 if view == "table" else PAGE_SIZE
    total = len(gs)
    page = max(1, page)
    pages = max(1, -(-total // size))
    items = gs[(page - 1) * size: page * size]
    cams = groups.cameras(s) or cameras_in_db()
    ref = groups.ref_camera(s, cams)
    for g in items:
        g["per_cam"] = groups.per_camera(g)
        g["per_cam_f"] = groups.per_camera(g, "speed_frigate")
        g["per_cam_r"] = groups.per_camera(g, "speed_radar")
    return tpl.TemplateResponse("passes.html", ctx(
        request, s=s, f=f, sort=sort, view=view, items=items, total=total,
        page=page, pages=pages, qs=qs(f, sort=sort, view=view if view == "table" else ""),
        labels=labels_in_db(), cameras=cams, ref=ref, other_cams=[c for c in cams if c != ref],
        summary=summary))


@app.get("/passes/{pid}")
def pass_detail(request: Request, pid: int):
    s = settings_for(request)
    g = get_group(pid, s)
    for m in g["members"]:
        m["direction_label"] = {"L2R": s["dir_l2r"], "R2L": s["dir_r2l"]}.get(m["direction"], "")
        m["links"] = groups.recording_links(m, s)
    c = db.conn()
    prev = c.execute("SELECT id FROM passes WHERE id = group_id AND ts < ? ORDER BY ts DESC LIMIT 1", (g["ts"],)).fetchone()
    nxt = c.execute("SELECT id FROM passes WHERE id = group_id AND ts > ? ORDER BY ts ASC LIMIT 1", (g["ts"],)).fetchone()
    ref = groups.ref_camera(s, cameras_in_db())
    pc = groups.per_camera(g)
    for m in g["members"]:
        m["delta_ref"] = (m["speed"] - pc[ref]) if (m["camera"] != ref and ref in pc and m["speed"] is not None) else None
    expected = groups.cameras(s) or cameras_in_db()
    missing = [cam for cam in expected if cam not in g["cameras"]] if len(expected) > 1 else []
    return tpl.TemplateResponse("detail.html", ctx(
        request, s=s, g=g, missing=missing, ref=ref, calibrated=request.query_params.get("calibrated"), prev=prev[0] if prev else None, next=nxt[0] if nxt else None))


@app.post("/passes/{pid}")
async def pass_update(request: Request, pid: int):
    """Uloží vyřazení jednotlivých měření a poznámku k průjezdu."""
    s = db.get_settings()
    g = get_group(pid, s)
    form = await request.form()
    c = db.conn()
    exclude_all = form.get("exclude_all") == "1"
    for m in g["members"]:
        ex = 1 if (exclude_all or form.get(f"excluded_{m['id']}")) else 0
        c.execute("UPDATE passes SET excluded = ? WHERE id = ?", (ex, m["id"]))
    note = (form.get("note") or "").strip() or None
    c.execute("UPDATE passes SET note = NULL WHERE group_id = ?", (g["id"],))
    c.execute("UPDATE passes SET note = ? WHERE id = ?", (note, g["id"]))
    c.commit()
    groups.invalidate(g["id"])
    groups.bump()
    return RedirectResponse(f"/passes/{g['id']}", 303)


@app.post("/passes/{pid}/split")
def pass_split(pid: int):
    """Odpojí měření od skupiny (špatně spárované auto)."""
    row = get_pass(pid)
    gid = row["group_id"]
    c = db.conn()
    if gid == pid:   # odpojujeme první měření -> zbytek skupiny dostane nové id
        rest = [r[0] for r in c.execute("SELECT id FROM passes WHERE group_id = ? AND id != ? ORDER BY ts", (gid, pid))]
        if rest:
            c.execute(f"UPDATE passes SET group_id = ? WHERE id IN ({','.join('?' * len(rest))})", [rest[0]] + rest)
            groups.invalidate(rest[0])
    c.execute("UPDATE passes SET group_id = id WHERE id = ?", (pid,))
    c.commit()
    groups.invalidate(pid)
    groups.bump()
    return RedirectResponse(f"/passes/{pid}", 303)


@app.post("/passes/{pid}/delete")
def pass_delete(pid: int):
    """Smaže celý průjezd (všechna měření i fotky)."""
    s = db.get_settings()
    g = get_group(pid, s)
    c = db.conn()
    for m in g["members"]:
        remove_files(m)
        c.execute("DELETE FROM passes WHERE id = ?", (m["id"],))
    c.commit()
    groups.bump()
    return RedirectResponse("/passes", 303)


@app.get("/stats")
def stats_page(request: Request):
    s = settings_for(request)
    f = filters_from(request, s)
    if not f["date_from"] and not f["date_to"]:
        f["date_from"], f["date_to"] = groups.default_range()
    period = request.query_params.get("period", "day")
    if period not in ("day", "week", "month"):
        period = "day"
    gs = groups.load(f, s)
    return tpl.TemplateResponse("stats.html", ctx(
        request, s=s, f=f, period=period, periods=stats.PERIODS, labels=labels_in_db(), cameras=cameras_in_db(),
        summary=stats.summary(gs, s),
        rows=stats.grouped(gs, s, period),
        hourly=stats.grouped(gs, s, "hour"),
        dow=stats.grouped(gs, s, "dow"),
        hist=stats.histogram(gs, s),
        by_dir=stats.grouped(gs, s, "dir"),
        by_label=stats.grouped(gs, s, "label"),
        by_cam=stats.grouped(gs, s, "camera"),
        qs=qs(f)))


def num(v):
    return fmt(v, 1).replace(".", ",")


def stats_csv(rows, period: str, s) -> str:
    buf = io.StringIO()
    buf.write("﻿")  # BOM, ať Excel pozná UTF-8
    w = csv.writer(buf, delimiter=";")
    w.writerow([stats.PERIODS.get(period, (period,))[0].lower(), "pocet_aut", "zmereno", "prumer_kmh",
                "median_kmh", "p85_kmh", "min_kmh", "max_kmh", f"nad_{s['speed_limit']}_pocet", "nad_limitem_pct"])
    for a in rows:
        w.writerow([a["label"], a["count"], a["measured"]] + [num(a[k]) for k in ("avg", "median", "p85", "min", "max")] +
                   [a["over"], num(a["over_pct"])])
    return buf.getvalue()


def passes_csv(gs, s, photo_names=None) -> str:
    cams = sorted({c for g in gs for c in g["cameras"]})
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf, delimiter=";")
    w.writerow(["id", "cas", "typ", "smer", "rychlost_kmh", "max_rychlost_kmh", "nad_limitem", "pocet_kamer"] +
               [f"rychlost_{c}" for c in cams] + ["vyrazeno", "poznamka", "fotka"])
    for g in gs:
        per = {m["camera"]: m["speed"] for m in g["members"] if not m["excluded"]}
        w.writerow([g["id"], g["ts_local"], g["label"], g["direction_label"], num(g["speed"]), num(g["speed_max_cal"]),
                    "ano" if g["over"] else "ne", len(set(g["cameras"]))] + [num(per.get(c)) for c in cams] +
                   ["ano" if g["excluded"] else "ne", g["note"] or "", (photo_names or {}).get(g["id"], "")])
    return buf.getvalue()


@app.get("/export.csv")
def export_csv(request: Request):
    s = settings_for(request)
    gs = groups.load(filters_from(request, s), s)
    return Response(passes_csv(gs, s), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="prujezdy.csv"'})


@app.get("/export-stats.csv")
def export_stats_csv(request: Request):
    s = settings_for(request)
    f = filters_from(request, s)
    period = request.query_params.get("period", "day")
    if period not in stats.PERIODS:
        period = "day"
    gs = groups.load(f, s)
    return Response(stats_csv(stats.grouped(gs, s, period), period, s), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="statistika_{period}.csv"'})


@app.get("/export.zip")
def export_zip(request: Request):
    """Balík pro město: CSV průjezdů, statistiky a GDPR fotky (nikdy originály), jedna fotka na auto."""
    s = settings_for(request)
    f = filters_from(request, s)
    photos = request.query_params.get("photos", "overlay")   # overlay | gdpr | none
    gs = groups.load(f, s)
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False, dir=db.DATA_DIR)
    names = {}
    missing = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        if photos != "none":
            for g in gs:
                if not g["photo_id"]:
                    continue
                row = get_pass(g["photo_id"])
                path = render_overlay(row, s) if photos == "overlay" else photo_src(row, "gdpr")
                if s["anon_enabled"] and row["persons"] is None:
                    path = None   # ještě neprošlo anonymizací
                if path is None:
                    missing += 1
                    continue
                name = f"fotky/{g['ts_local'][:10]}/{g['ts_local'][11:19].replace(':', '')}_{g['id']}.jpg"
                z.write(path, name, compress_type=zipfile.ZIP_STORED)
                names[g["id"]] = name
        z.writestr("prujezdy.csv", passes_csv(gs, s, names))
        for period in ("day", "week", "month", "hour", "dow"):
            z.writestr(f"statistika_{period}.csv", stats_csv(stats.grouped(gs, s, period), period, s))
        a = stats.summary(gs, s)
        multi = any(len(set(g["cameras"])) > 1 for g in gs)
        z.writestr("souhrn.txt", "\n".join(x for x in [
            "Měření rychlosti – souhrn",
            f"Období: {f['date_from'] or 'začátek'} – {f['date_to'] or 'dnes'}",
            f"Místo: {s['location_text'] or '-'}",
            f"Rychlostní limit: {s['speed_limit']} km/h",
            "",
            f"Počet vozidel: {a['count']} (změřeno {a['measured']})",
            f"Průměrná rychlost: {fmt(a['avg'], 1)} km/h",
            f"Medián: {fmt(a['median'], 1)} km/h",
            f"85. percentil: {fmt(a['p85'], 1)} km/h",
            f"Nejnižší / nejvyšší: {fmt(a['min'], 1)} / {fmt(a['max'], 1)} km/h",
            f"Nad limitem: {a['over']} ({fmt(a['over_pct'], 1)} %)",
            "",
            "Rychlost je odhad z kamerového záznamu (Frigate NVR, kalibrováno kontrolní jízdou),",
            "slouží pro statistické účely, ne jako podklad pro správní řízení.",
            "Vozidla zachycená více kamerami jsou započítána jednou, rychlost je průměr z kamer." if multi else None,
            "Osoby na fotkách jsou automaticky začerněny/anonymizovány." if s["anon_enabled"] else None,
            f"Fotek bez dokončené anonymizace (nevloženo): {missing}" if missing else None,
            "Vyřazená (chybná) měření nejsou zahrnuta." if not f["include_excluded"] else None,
        ] if x is not None))
    tmp.close()
    fname = f"mereni_rychlosti_{f['date_from'] or 'vse'}_{f['date_to'] or ''}.zip".replace("_.zip", ".zip")

    def stream():
        try:
            with open(tmp.name, "rb") as fh:
                while chunk := fh.read(1 << 20):
                    yield chunk
        finally:
            os.remove(tmp.name)

    return StreamingResponse(stream(), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---------- fotky ----------
def photo_src(row, variant: str):
    """Cesta k souboru podle varianty: orig | gdpr. Bez GDPR verze vrací None."""
    rel = row["photo"] if variant == "orig" else row["photo_gdpr"]
    if not rel:
        return None
    path = os.path.join(db.SNAP_DIR, rel)
    return path if os.path.exists(path) else None


def render_overlay(row, s) -> str:
    """Vrátí cestu k (cachované) fotce s overlayem. Rychlost = kombinovaná za celý průjezd."""
    cached = os.path.join(db.CACHE_DIR, f"{row['id']}.jpg")
    if not os.path.exists(cached):
        base = None
        if s["overlay_on_gdpr"] and s["anon_enabled"]:
            base = photo_src(row, "gdpr")
            if base is None:
                return None   # GDPR verze ještě není hotová – nikdy nekreslit do originálu potají
        else:
            base = photo_src(row, "orig")
        if base is None:
            return None
        info = enrich(row, s)
        g = groups.get(row["id"], s)
        if g:
            info["speed"] = g["speed"]
            info["direction_label"] = g["direction_label"] or info["direction_label"]
        img = overlay.render(Image.open(base), info, s)
        with open(cached, "wb") as fh:
            fh.write(overlay.to_jpeg(img))
    return cached


@app.get("/photo/{pid}.jpg")
def photo(request: Request, pid: int):
    """?v=overlay (výchozí) | gdpr | orig, &download=1"""
    variant = request.query_params.get("v", "overlay")
    download = request.query_params.get("download") == "1"
    row = get_pass(pid)
    if not row["photo"]:
        raise HTTPException(404, "Fotka není k dispozici")
    if variant == "overlay":
        path = render_overlay(row, db.get_settings())
    else:
        path = photo_src(row, "orig" if variant == "orig" else "gdpr")
    if path is None:
        raise HTTPException(404, "Tahle verze fotky zatím není hotová")
    headers = {"Cache-Control": "no-cache"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="prujezd_{pid}_{variant}.jpg"'
    return FileResponse(path, media_type="image/jpeg", headers=headers)


@app.get("/thumb/{pid}.jpg")
def thumb(pid: int):
    path = os.path.join(db.THUMB_DIR, f"{pid}.jpg")
    if not os.path.exists(path):
        row = get_pass(pid)
        src = photo_src(row, "gdpr")   # náhledy jen z GDPR verze
        if src is None:
            raise HTTPException(404)
        img = Image.open(src).convert("RGB")
        img.thumbnail((480, 480))
        img.save(path, "JPEG", quality=80)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


@app.get("/preview.jpg")
def preview(request: Request):
    """Náhled overlaye s aktuálním (i neuloženým) nastavením."""
    s = db.get_settings()
    s.update(parse_settings_form(dict(request.query_params), s, partial=True))
    row = db.conn().execute(
        "SELECT * FROM passes WHERE photo_gdpr IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
    src = photo_src(row, "gdpr") if row else None
    if src:
        img = Image.open(src)
        p = enrich(row, s)
    else:
        img = overlay.placeholder()
        p = {"speed": float(s["speed_limit"]) + 12, "ts_local": "2026-12-12 13:07:52",
             "direction_label": s["dir_l2r"]}
    return Response(overlay.to_jpeg(overlay.render(img, p, s)), media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


# ---------- nastavení ----------
BOOL_KEYS = [k for k, v in db.DEFAULTS.items() if isinstance(v, bool)]
NUM_KEYS = [k for k, v in db.DEFAULTS.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
POSITIONS = ["top-left", "top-right", "bottom-left", "bottom-right"]
ANON_MODES = ["black", "pixelate", "blur"]


def parse_settings_form(form: dict, current: dict, partial=False) -> dict:
    out = {}
    for k, default in db.DEFAULTS.items():
        if k in BOOL_KEYS:
            if partial and "_form" not in form:
                continue
            out[k] = form.get(k) in ("on", "1", "true")
        elif k in NUM_KEYS:
            if k not in form:
                continue
            try:
                v = float(str(form[k]).replace(",", "."))
                out[k] = int(v) if isinstance(default, int) else v
            except ValueError:
                pass
        elif k in form:
            out[k] = str(form[k]).strip()
    for k in ("ov_text_pos", "ov_sign_pos"):
        if k in out and out[k] not in POSITIONS:
            out[k] = current[k]
    if "speed_source" in out and out["speed_source"] not in ("frigate", "radar"):
        out["speed_source"] = current["speed_source"]
    if "anon_mode" in out and out["anon_mode"] not in ANON_MODES:
        out["anon_mode"] = current["anon_mode"]
    return out


@app.get("/settings")
def settings_page(request: Request, saved: int = 0, reprocess: int = -1):
    s = db.get_settings()
    cams = cameras_in_db()
    ref = groups.ref_camera(s, cams)
    days = int(request.query_params.get("cal_days", 30))
    report, radar_rep = [], []
    frm, to = groups.default_range(days - 1)
    recent = groups.load({"date_from": frm, "date_to": to, "include_excluded": ""}, s)
    if ref and len(cams) > 1:
        report = groups.calibration_report(recent, s, ref)
    if ref:
        radar_rep = groups.radar_report(recent, s, ref)
    return tpl.TemplateResponse("settings.html", ctx(
        request, s=s, cal_report=report, radar_report=radar_rep, cal_ref=ref, cal_days=days,
        disk=storage.get(int(s.get("photo_retention_days") or 0), fresh=request.query_params.get("disk") == "fresh"),
        cleared=request.query_params.get("cleared"), recomputed=request.query_params.get("recomputed"),
        wiped=request.query_params.get("wiped"),
        zone_ranges=__import__("app.ingest", fromlist=["zone_ranges"]).zone_ranges(), positions=POSITIONS, anon_modes=ANON_MODES, saved=saved,
        model_ok=anonymize.detector.available, queue=anonymize.queue_size(), reprocess=reprocess, has_custom=os.path.exists(db.SIGN_PATH),
        env={"MQTT_HOST": os.environ.get("MQTT_HOST", "mosquitto"),
             "FRIGATE_URL": os.environ.get("FRIGATE_URL", "http://frigate:5000"),
             "TZ": os.environ.get("TZ", "Europe/Prague")}))


ANON_KEYS = ("anon_enabled", "anon_mode", "anon_threshold", "anon_padding", "anon_block")


@app.post("/settings")
async def settings_save(request: Request):
    form = dict(await request.form())
    s = db.get_settings()
    new = parse_settings_form(form, s)
    db.save_settings(new)
    if any(k in new and new[k] != s[k] for k in ANON_KEYS):
        anonymize.reprocess_all()   # změna anonymizace -> přepočítat GDPR verze
    return RedirectResponse("/settings?saved=1", 303)


@app.post("/settings/apply-calibration")
async def apply_calibration(request: Request):
    """Uloží navržený koeficient kamery do 'Kalibrace kamer'."""
    form = await request.form()
    cam, val = (form.get("camera") or "").strip(), (form.get("value") or "").strip()
    key = "radar_scale" if form.get("field") == "radar_scale" else "cam_calibration"
    s = db.get_settings()
    cal = groups.parse_cal(s.get(key, ""))
    try:
        cal[cam] = round(float(val.replace(",", ".")), 3)
    except ValueError:
        raise HTTPException(400, "Neplatná hodnota")
    db.save_settings({key: ", ".join(f"{k}={v}" for k, v in cal.items())})
    groups.bump()
    return RedirectResponse("/settings?saved=1#kalibrace", 303)


@app.post("/settings/recompute-radar")
def settings_recompute_radar():
    from .ingest import recompute_radar
    n = recompute_radar(force=True)
    return RedirectResponse(f"/settings?saved=1&recomputed={n}#radar", 303)


# ---------- nebezpečná zóna: mazání dat ----------
def _wipe_selection(q) -> tuple:
    """Vrátí (popis, seznam řádků k smazání). Maže se po celých průjezdech (skupinách)."""
    import time as _t
    mode = q.get("mode")
    c = db.conn()
    if mode == "hours":
        n = max(1, int(float(q.get("n") or 1)))
        where, params, label = "ts >= ?", [_t.time() - n * 3600], f"posledních {n} h"
    elif mode == "days":
        n = max(1, int(float(q.get("n") or 1)))
        where, params, label = "ts >= ?", [_t.time() - n * 86400], f"posledních {n} dní"
    elif mode == "range":
        frm, to = q.get("from") or "0000-01-01", q.get("to") or "9999-12-31"
        where, params, label = "ts_local >= ? AND ts_local < date(?, '+1 day')", [frm, to], f"od {frm} do {to}"
    elif mode == "all":
        where, params, label = "1 = 1", [], "všechna data"
    else:
        raise HTTPException(400, "Neznámý způsob mazání")
    gids = [r[0] for r in c.execute(f"SELECT DISTINCT group_id FROM passes WHERE id = group_id AND {where}", params)]
    rows = []
    for i in range(0, len(gids), 500):
        chunk = gids[i:i + 500]
        rows += c.execute(f"SELECT id, photo, ts_local FROM passes WHERE group_id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    return label, gids, rows


@app.get("/settings/wipe")
def wipe_preview(request: Request):
    label, gids, rows = _wipe_selection(request.query_params)
    size = 0
    for r in rows:
        for p in ([os.path.join(db.SNAP_DIR, r["photo"]), os.path.join(db.SNAP_DIR, anonymize.gdpr_rel(r["photo"]))] if r["photo"] else []) + \
                 [os.path.join(db.THUMB_DIR, f"{r['id']}.jpg"), os.path.join(db.CACHE_DIR, f"{r['id']}.jpg")]:
            try:
                size += os.path.getsize(p)
            except OSError:
                pass
    span = (min(r["ts_local"] for r in rows), max(r["ts_local"] for r in rows)) if rows else None
    return tpl.TemplateResponse("wipe.html", ctx(
        request, label=label, cars=len(gids), measurements=len(rows), size=size, span=span,
        params=dict(request.query_params)))


@app.post("/settings/wipe")
async def wipe_do(request: Request):
    form = dict(await request.form())
    if (form.get("confirm") or "").strip().upper() != "SMAZAT":
        raise HTTPException(400, "Pro potvrzení napiš SMAZAT")
    label, gids, rows = _wipe_selection(form)
    c = db.conn()
    for r in rows:
        remove_files(r)
    ids = [r["id"] for r in rows]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        c.execute(f"DELETE FROM passes WHERE id IN ({','.join('?' * len(chunk))})", chunk)
    c.commit()
    if form.get("mode") == "all":
        c.execute("VACUUM")
    groups.bump()
    storage.clear_cache_dir() if form.get("mode") == "all" else None
    logging.getLogger("wipe").warning("Smazáno %d průjezdů (%d měření): %s", len(gids), len(ids), label)
    return RedirectResponse(f"/settings?wiped={len(gids)}#danger", 303)


@app.post("/settings/clear-cache")
def settings_clear_cache():
    n = storage.clear_cache_dir()
    return RedirectResponse(f"/settings?cleared={n}#uloziste", 303)


@app.post("/settings/reprocess")
def settings_reprocess():
    n = anonymize.reprocess_all()
    return RedirectResponse(f"/settings?saved=1&reprocess={n}#gdpr", 303)


@app.post("/settings/sign")
async def sign_upload(file: UploadFile = File(...)):
    data = await file.read()
    try:
        img = Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Soubor není obrázek")
    img.thumbnail((800, 800))
    img.save(db.SIGN_PATH, "PNG")
    db.save_settings({"sign_custom": True})
    return RedirectResponse("/settings?saved=1#overlay", 303)


@app.post("/settings/sign/delete")
def sign_delete():
    try:
        os.remove(db.SIGN_PATH)
    except OSError:
        pass
    db.save_settings({"sign_custom": False})
    return RedirectResponse("/settings?saved=1#overlay", 303)


@app.get("/sign.png")
def sign_png():
    s = db.get_settings()
    img = overlay._sign_image(s, 160)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/src/{mode}")
def set_source(request: Request, mode: str):
    """Přepne zobrazený zdroj rychlosti (auto = podle nastavení) a vrátí se zpět."""
    back = request.headers.get("referer") or "/"
    resp = RedirectResponse(back, 303)
    if mode in ("frigate", "radar"):
        resp.set_cookie("src", mode, max_age=365 * 86400, samesite="lax")
    else:
        resp.delete_cookie("src")
    return resp


@app.post("/passes/{pid}/calibrate")
async def pass_calibrate(request: Request, pid: int):
    """Kalibrace podle známé (GPS) rychlosti tohoto měření: radar nebo Frigate koeficient kamery."""
    form = await request.form()
    row = get_pass(pid)
    try:
        real = float(str(form.get("real", "")).replace(",", "."))
    except ValueError:
        raise HTTPException(400, "Zadej skutečnou rychlost v km/h")
    target = form.get("target")
    s = db.get_settings()
    if target == "radar":
        if not row["radar_raw"]:
            raise HTTPException(400, "U tohoto měření chybí dráha – radar ho neumí spočítat")
        key, val = "radar_scale", real / row["radar_raw"]
        cal_key = f"{row['camera']}:{row['direction']}" if row["direction"] else row["camera"]
    else:
        if not row["speed_avg"]:
            raise HTTPException(400, "Frigate u tohoto měření rychlost neposlal")
        key, val = "cam_calibration", real / row["speed_avg"]
        cal_key = f"{row['camera']}:{row['direction']}" if row["direction"] else row["camera"]
    cal = groups.parse_cal(s.get(key, ""))
    cal[cal_key] = round(val, 3)
    db.save_settings({key: ", ".join(f"{k}={v}" for k, v in cal.items())})
    groups.bump()
    return RedirectResponse(f"/passes/{pid}?calibrated={target}", 303)


@app.get("/health")
def health():
    c = db.conn()
    n = c.execute("SELECT COUNT(*) FROM passes").fetchone()[0]
    return JSONResponse({"mqtt_connected": ingestor.connected, "anon_queue": anonymize.queue_size(),
                         "last_message": ingestor.last_message, "passes": n})
