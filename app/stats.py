"""Statistiky nad průjezdy (skupinami měření). Vstupem je seznam z groups.load()."""
from collections import OrderedDict
from datetime import date, timedelta

PERIODS = {
    "day": ("Den", None),
    "week": ("Týden", None),
    "month": ("Měsíc", None),
    "hour": ("Hodina dne", None),
    "dow": ("Den v týdnu", None),
}
DOW = ["Ne", "Po", "Út", "St", "Čt", "Pá", "So"]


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
    severe = sum(1 for v in speeds if v > limit + 10)
    pct = lambda x: (x / n * 100) if n else None  # noqa: E731
    return {
        "b_ok": n - over, "b_mild": over - severe, "b_bad": severe,             # pásma: ≤ limit, do +10, přes +10
        "b_ok_pct": pct(n - over), "b_mild_pct": pct(over - severe), "b_bad_pct": pct(severe),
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


def _extremes(a: dict, items: list) -> dict:
    """Doplní id nejrychlejšího a nejpomalejšího průjezdu (pro odkaz na detail)."""
    measured = [g for g in items if g["speed"] is not None]
    a["max_id"] = max(measured, key=lambda g: g["speed"])["id"] if measured else None
    a["min_id"] = min(measured, key=lambda g: g["speed"])["id"] if measured else None
    return a


def summary(gs: list, s: dict) -> dict:
    a = aggregate(len(gs), [g["speed"] for g in gs if g["speed"] is not None], float(s["speed_limit"]))
    return _extremes(a, gs)


def key_for(period: str, g: dict):
    t = g["ts_local"]
    if period == "day":
        return t[:10]
    if period == "week":
        d = date.fromisoformat(t[:10])
        return (d - timedelta(days=d.weekday())).isoformat()
    if period == "month":
        return t[:7]
    if period == "hour":
        return t[11:13]
    if period == "dow":
        return str((date.fromisoformat(t[:10]).weekday() + 1) % 7)   # 0 = neděle
    if period == "dir":
        return g["direction"]
    if period == "label":
        return g["label"]
    if period == "camera":
        return "+".join(sorted(set(g["cameras"])))
    return None


def grouped(gs: list, s: dict, period: str) -> list:
    limit = float(s["speed_limit"])
    buckets: "OrderedDict[str, list]" = OrderedDict()
    for g in sorted(gs, key=lambda g: (key_for(period, g) or "")):
        buckets.setdefault(key_for(period, g), []).append(g)
    out = []
    for k, items in buckets.items():
        a = _extremes(aggregate(len(items), [g["speed"] for g in items if g["speed"] is not None], limit), items)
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


def histogram(gs: list, s: dict, step: int = 5) -> list:
    bins: dict = {}
    for g in gs:
        if g["speed"] is None:
            continue
        b = int(g["speed"] // step) * step
        bins[b] = bins.get(b, 0) + 1
    if not bins:
        return []
    return [{"label": f"{b}–{b + step}", "from": b, "count": bins.get(b, 0)}
            for b in range(min(bins), max(bins) + step, step)]
