"""Filtry a statistiky nad průjezdy. Kalibrace se aplikuje až při čtení."""
from collections import OrderedDict

from . import db

PERIODS = {
    "day": ("Den", "substr(ts_local, 1, 10)"),
    "week": ("Týden", "date(substr(ts_local, 1, 10), '-6 days', 'weekday 1')"),   # pondělí týdne
    "month": ("Měsíc", "substr(ts_local, 1, 7)"),
    "hour": ("Hodina dne", "substr(ts_local, 12, 2)"),
    "dow": ("Den v týdnu", "strftime('%w', ts_local)"),
}
DOW = ["Ne", "Po", "Út", "St", "Čt", "Pá", "So"]


def build_where(f: dict, cal: float):
    w, p = [], []
    if not f.get("include_excluded"):
        w.append("excluded = 0")
    if f.get("date_from"):
        w.append("ts_local >= ?")
        p.append(f["date_from"])
    if f.get("date_to"):
        w.append("ts_local < date(?, '+1 day')")
        p.append(f["date_to"])
    if f.get("label"):
        w.append("label = ?")
        p.append(f["label"])
    if f.get("direction"):
        w.append("direction = ?")
        p.append(f["direction"])
    if f.get("min_speed") not in (None, ""):
        w.append("speed_avg * ? >= ?")
        p += [cal, float(f["min_speed"])]
    if f.get("max_speed") not in (None, ""):
        w.append("speed_avg * ? <= ?")
        p += [cal, float(f["max_speed"])]
    if f.get("over_limit"):
        w.append("speed_avg * ? > ?")
        p += [cal, float(f["limit"])]
    return ("WHERE " + " AND ".join(w)) if w else "", p


def percentile(sorted_vals, q):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def aggregate(count: int, speeds: list, limit: float) -> dict:
    speeds = sorted(speeds)
    n = len(speeds)
    over = sum(1 for v in speeds if v > limit)
    return {
        "count": count,
        "measured": n,
        "avg": sum(speeds) / n if n else None,
        "median": percentile(speeds, 0.5),
        "p85": percentile(speeds, 0.85),
        "min": speeds[0] if n else None,
        "max": speeds[-1] if n else None,
        "over": over,
        "over_pct": (over / n * 100) if n else None,
    }


def summary(f: dict, s: dict) -> dict:
    cal = float(s["calibration"])
    where, p = build_where(f, cal)
    rows = db.conn().execute(f"SELECT speed_avg FROM passes {where}", p).fetchall()
    speeds = [r[0] * cal for r in rows if r[0] is not None]
    return aggregate(len(rows), speeds, float(s["speed_limit"]))


def grouped(f: dict, s: dict, period: str, key_col: str | None = None) -> list:
    cal = float(s["calibration"])
    expr = key_col or PERIODS[period][1]
    where, p = build_where(f, cal)
    rows = db.conn().execute(
        f"SELECT {expr} AS k, speed_avg FROM passes {where} ORDER BY k", p
    ).fetchall()
    groups: "OrderedDict[str, list]" = OrderedDict()
    counts: dict = {}
    for r in rows:
        k = r["k"]
        groups.setdefault(k, [])
        counts[k] = counts.get(k, 0) + 1
        if r["speed_avg"] is not None:
            groups[k].append(r["speed_avg"] * cal)
    limit = float(s["speed_limit"])
    out = []
    for k, speeds in groups.items():
        a = aggregate(counts[k], speeds, limit)
        a["key"] = k
        a["label"] = label_for(period, k)
        out.append(a)
    if period == "hour":
        have = {a["key"] for a in out}
        for h in range(24):
            k = f"{h:02d}"
            if k not in have:
                out.append({**aggregate(0, [], limit), "key": k, "label": f"{h}:00"})
        out.sort(key=lambda a: a["key"])
    if period == "dow":
        order = ["1", "2", "3", "4", "5", "6", "0"]
        out.sort(key=lambda a: order.index(a["key"]) if a["key"] in order else 9)
    return out


def label_for(period: str, k):
    if k is None:
        return "neznámý"
    if period == "hour":
        return f"{int(k)}:00"
    if period == "dow":
        return DOW[int(k)]
    if period == "day":
        y, m, d = k.split("-")
        return f"{int(d)}. {int(m)}. {y}"
    if period == "week":
        y, m, d = k.split("-")
        return f"od {int(d)}. {int(m)}. {y}"
    if period == "month":
        y, m = k.split("-")
        return f"{int(m)}/{y}"
    return str(k)


def histogram(f: dict, s: dict, step: int = 5) -> list:
    cal = float(s["calibration"])
    where, p = build_where(f, cal)
    rows = db.conn().execute(f"SELECT speed_avg FROM passes {where}", p).fetchall()
    bins: dict = {}
    for r in rows:
        if r[0] is None:
            continue
        b = int(r[0] * cal // step) * step
        bins[b] = bins.get(b, 0) + 1
    if not bins:
        return []
    return [{"label": f"{b}–{b + step}", "from": b, "count": bins.get(b, 0)}
            for b in range(min(bins), max(bins) + step, step)]
