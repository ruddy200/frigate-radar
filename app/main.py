import base64
import csv
import io
import logging
import os
import secrets
import tempfile
import threading
import zipfile
from datetime import date, timedelta
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image

from . import anonymize, db, overlay, stats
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
ingestor = Ingestor()


def fmt(v, digits=0):
    return "–" if v is None else f"{v:.{digits}f}"


tpl.env.filters["n"] = fmt
tpl.env.filters["czdt"] = lambda s: overlay.fmt_time(s) if s else ""


@app.on_event("startup")
def startup():
    db.init()
    if os.environ.get("MQTT_DISABLED") != "1":
        ingestor.start()
    threading.Thread(target=cleanup_loop, daemon=True, name="cleanup").start()
    threading.Thread(target=anonymize.worker, daemon=True, name="anon").start()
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
def enrich(row, s) -> dict:
    p = dict(row)
    cal = float(s["calibration"])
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


def labels_in_db():
    return [r[0] for r in db.conn().execute("SELECT DISTINCT label FROM passes ORDER BY label")]


def ctx(request: Request, **kw):
    s = kw.pop("s", None) or db.get_settings()
    return {"request": request, "s": s, "mqtt_ok": ingestor.connected,
            "mqtt_disabled": os.environ.get("MQTT_DISABLED") == "1", **kw}


# ---------- stránky ----------
@app.get("/")
def dashboard(request: Request):
    s = db.get_settings()
    today = date.today()
    t = today.isoformat()
    week_from = (today - timedelta(days=today.weekday())).isoformat()
    month_from = today.replace(day=1).isoformat()
    last30 = (today - timedelta(days=29)).isoformat()
    kpis = {
        "today": stats.summary({"date_from": t, "date_to": t}, s),
        "week": stats.summary({"date_from": week_from, "date_to": t}, s),
        "month": stats.summary({"date_from": month_from, "date_to": t}, s),
        "all": stats.summary({}, s),
    }
    daily = stats.grouped({"date_from": last30, "date_to": t}, s, "day")
    hourly = stats.grouped({"date_from": t, "date_to": t}, s, "hour")
    latest = [enrich(r, s) for r in db.conn().execute(
        "SELECT * FROM passes WHERE excluded = 0 ORDER BY ts DESC LIMIT 12")]
    fastest = [enrich(r, s) for r in db.conn().execute(
        "SELECT * FROM passes WHERE excluded = 0 AND ts_local >= ? AND speed_avg IS NOT NULL "
        "ORDER BY speed_avg DESC LIMIT 5", (week_from,))]
    return tpl.TemplateResponse("dashboard.html", ctx(
        request, s=s, kpis=kpis, daily=daily, hourly=hourly, latest=latest, fastest=fastest,
        week_from=week_from, today=t))


@app.get("/passes")
def passes(request: Request, page: int = 1):
    s = db.get_settings()
    f = filters_from(request, s)
    cal = float(s["calibration"])
    where, p = stats.build_where(f, cal)
    sort = request.query_params.get("sort", "new")
    order = {"new": "ts DESC", "old": "ts ASC", "fast": "speed_avg DESC", "slow": "speed_avg ASC"}.get(sort, "ts DESC")
    c = db.conn()
    total = c.execute(f"SELECT COUNT(*) FROM passes {where}", p).fetchone()[0]
    page = max(1, page)
    rows = c.execute(f"SELECT * FROM passes {where} ORDER BY {order} NULLS LAST LIMIT ? OFFSET ?",
                     p + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
    pages = max(1, -(-total // PAGE_SIZE))
    return tpl.TemplateResponse("passes.html", ctx(
        request, s=s, f=f, sort=sort, items=[enrich(r, s) for r in rows], total=total,
        page=page, pages=pages, qs=qs(f, sort=sort), labels=labels_in_db(),
        summary=stats.summary(f, s)))


@app.get("/passes/{pid}")
def pass_detail(request: Request, pid: int):
    s = db.get_settings()
    p = enrich(get_pass(pid), s)
    c = db.conn()
    prev = c.execute("SELECT id FROM passes WHERE ts < ? ORDER BY ts DESC LIMIT 1", (p["ts"],)).fetchone()
    nxt = c.execute("SELECT id FROM passes WHERE ts > ? ORDER BY ts ASC LIMIT 1", (p["ts"],)).fetchone()
    return tpl.TemplateResponse("detail.html", ctx(
        request, s=s, p=p, prev=prev[0] if prev else None, next=nxt[0] if nxt else None))


@app.post("/passes/{pid}")
def pass_update(pid: int, excluded: str = Form(""), note: str = Form("")):
    get_pass(pid)
    c = db.conn()
    c.execute("UPDATE passes SET excluded = ?, note = ? WHERE id = ?",
              (1 if excluded else 0, note.strip() or None, pid))
    c.commit()
    try:
        os.remove(os.path.join(db.CACHE_DIR, f"{pid}.jpg"))
    except OSError:
        pass
    return RedirectResponse(f"/passes/{pid}", 303)


@app.post("/passes/{pid}/delete")
def pass_delete(pid: int):
    row = get_pass(pid)
    if row["photo"]:
        for path in (os.path.join(db.SNAP_DIR, row["photo"]),
                     os.path.join(db.SNAP_DIR, anonymize.gdpr_rel(row["photo"])),
                     os.path.join(db.THUMB_DIR, f"{pid}.jpg"),
                     os.path.join(db.CACHE_DIR, f"{pid}.jpg")):
            try:
                os.remove(path)
            except OSError:
                pass
    c = db.conn()
    c.execute("DELETE FROM passes WHERE id = ?", (pid,))
    c.commit()
    return RedirectResponse("/passes", 303)


@app.get("/stats")
def stats_page(request: Request):
    s = db.get_settings()
    f = filters_from(request, s)
    if not f["date_from"] and not f["date_to"]:
        f["date_from"] = (date.today() - timedelta(days=29)).isoformat()
        f["date_to"] = date.today().isoformat()
    period = request.query_params.get("period", "day")
    if period not in ("day", "week", "month"):
        period = "day"
    return tpl.TemplateResponse("stats.html", ctx(
        request, s=s, f=f, period=period, periods=stats.PERIODS, labels=labels_in_db(),
        summary=stats.summary(f, s),
        rows=stats.grouped(f, s, period),
        hourly=stats.grouped(f, s, "hour"),
        dow=stats.grouped(f, s, "dow"),
        hist=stats.histogram(f, s),
        by_dir=stats.grouped(f, s, "dir", key_col="direction"),
        by_label=stats.grouped(f, s, "label", key_col="label"),
        qs=qs(f)))


def stats_csv(rows, period: str, s) -> str:
    buf = io.StringIO()
    buf.write("\ufeff")  # BOM, ať Excel pozná UTF-8
    w = csv.writer(buf, delimiter=";")
    w.writerow([stats.PERIODS.get(period, (period,))[0].lower(), "pocet_aut", "zmereno", "prumer_kmh",
                "median_kmh", "p85_kmh", "min_kmh", "max_kmh", f"nad_{s['speed_limit']}_pocet", "nad_limitem_pct"])
    for a in rows:
        w.writerow([a["label"], a["count"], a["measured"]] +
                   [fmt(a[k], 1).replace(".", ",") for k in ("avg", "median", "p85", "min", "max")] +
                   [a["over"], fmt(a["over_pct"], 1).replace(".", ",")])
    return buf.getvalue()


def passes_csv(items, s, photo_names=None) -> str:
    buf = io.StringIO()
    buf.write("\ufeff")
    w = csv.writer(buf, delimiter=";")
    w.writerow(["id", "cas", "typ", "smer", "rychlost_kmh", "max_rychlost_kmh", "nad_limitem",
                "vyrazeno", "poznamka", "fotka"])
    for e in items:
        w.writerow([e["id"], e["ts_local"], e["label"], e["direction_label"],
                    fmt(e["speed"], 1).replace(".", ","), fmt(e["speed_max_cal"], 1).replace(".", ","),
                    "ano" if e["over"] else "ne", "ano" if e["excluded"] else "ne", e["note"] or "",
                    (photo_names or {}).get(e["id"], "")])
    return buf.getvalue()


@app.get("/export.csv")
def export_csv(request: Request):
    s = db.get_settings()
    f = filters_from(request, s)
    where, p = stats.build_where(f, float(s["calibration"]))
    items = [enrich(r, s) for r in db.conn().execute(f"SELECT * FROM passes {where} ORDER BY ts", p)]
    return Response(passes_csv(items, s), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="prujezdy.csv"'})


@app.get("/export-stats.csv")
def export_stats_csv(request: Request):
    s = db.get_settings()
    f = filters_from(request, s)
    period = request.query_params.get("period", "day")
    if period not in stats.PERIODS:
        period = "day"
    return Response(stats_csv(stats.grouped(f, s, period), period, s), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="statistika_{period}.csv"'})


@app.get("/export.zip")
def export_zip(request: Request):
    """Balík pro město: CSV průjezdů, statistiky a GDPR fotky (nikdy originály)."""
    s = db.get_settings()
    f = filters_from(request, s)
    photos = request.query_params.get("photos", "overlay")   # overlay | gdpr | none
    where, p = stats.build_where(f, float(s["calibration"]))
    items = [enrich(r, s) for r in db.conn().execute(f"SELECT * FROM passes {where} ORDER BY ts", p)]
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False, dir=db.DATA_DIR)
    names = {}
    missing = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        if photos != "none":
            for e in items:
                if not e["photo"]:
                    continue
                path = render_overlay(e, s) if photos == "overlay" else photo_src(e, "gdpr")
                if s["anon_enabled"] and e["persons"] is None:
                    path = None   # ještě neprošlo anonymizací
                if path is None:
                    missing += 1
                    continue
                name = f"fotky/{e['ts_local'][:10]}/{e['ts_local'][11:19].replace(':', '')}_{e['id']}.jpg"
                z.write(path, name, compress_type=zipfile.ZIP_STORED)
                names[e["id"]] = name
        z.writestr("prujezdy.csv", passes_csv(items, s, names))
        for period in ("day", "week", "month", "hour", "dow"):
            z.writestr(f"statistika_{period}.csv", stats_csv(stats.grouped(f, s, period), period, s))
        a = stats.summary(f, s)
        z.writestr("souhrn.txt", "\n".join([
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
            "Osoby na fotkách jsou automaticky začerněny/anonymizovány." if s["anon_enabled"] else "",
            f"Fotek bez dokončené anonymizace (nevloženo): {missing}" if missing else "",
            "Vyřazená (chybná) měření nejsou zahrnuta." if not f["include_excluded"] else "",
        ]))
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
    """Vrátí cestu k (cachované) fotce s overlayem."""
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
        img = overlay.render(Image.open(base), enrich(row, s), s)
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
    if "anon_mode" in out and out["anon_mode"] not in ANON_MODES:
        out["anon_mode"] = current["anon_mode"]
    return out


@app.get("/settings")
def settings_page(request: Request, saved: int = 0, reprocess: int = -1):
    return tpl.TemplateResponse("settings.html", ctx(
        request, positions=POSITIONS, anon_modes=ANON_MODES, saved=saved,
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


@app.get("/health")
def health():
    c = db.conn()
    n = c.execute("SELECT COUNT(*) FROM passes").fetchone()[0]
    return JSONResponse({"mqtt_connected": ingestor.connected, "anon_queue": anonymize.queue_size(),
                         "last_message": ingestor.last_message, "passes": n})
