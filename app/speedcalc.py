"""Rychlost počítaná radarem z dráhy objektu (path_data z Frigate).

Frigate posílá pozice spodního středu rámečku [x, y] (0–1) s časem. Silnice v záběru
vede zhruba vodorovně, takže rychlost podél silnice ≈ rychlost změny x.
Svislé poskakování rámečku (plot zakrývá kola, túje) se tím úplně ignoruje.

Sklon x(t) se počítá Theil–Senovým odhadem (medián sklonů všech dvojic bodů) – odolný
vůči jednotlivým skokům. Výsledek je v „šířkách obrazu za sekundu“; na km/h ho převede
koeficient kamery (radar_scale), který se kalibruje podle známé rychlosti.
"""
import json
from statistics import median

EDGE = 0.03          # body těsně u okraje obrazu – rámeček je tam oříznutý, ignorovat
MIN_POINTS = 3
MIN_SPAN = 0.25      # s – kratší dráha je moc nejistá


def parse_path(path_data) -> list:
    """path_data z Frigate: [[[x, y], t], ...] -> [(x, y, t)]"""
    out = []
    for item in path_data or []:
        try:
            (x, y), t = item[0], item[1]
            out.append((float(x), float(y), float(t)))
        except (TypeError, ValueError, IndexError):
            continue
    out.sort(key=lambda p: p[2])
    return out


def raw_speed(path, xrange=None) -> dict | None:
    """Rychlost z dráhy: nejdřív jen body v zóně; když jich je málo, i body kolem zóny (±10 % šířky),
    a nakonec celá dráha. Frigate ukládá body dráhy jen občas, takže v krátké zóně jich bývá málo."""
    if not xrange:
        return _raw_speed(path, None)
    for margin, mode in ((0.0, "zone"), (0.10, "near"), (None, "full")):
        xr = None if margin is None else (xrange[0] - margin, xrange[1] + margin)
        rs = _raw_speed(path, xr)
        if rs:
            rs["mode"] = mode
            return rs
    return None


def _raw_speed(path, xrange=None) -> dict | None:
    """Vrátí {'raw': šířky obrazu/s (kladné), 'n': bodů, 'span': s, 'spread': rozptyl} nebo None.
    xrange=(xmin, xmax): počítat jen z bodů v tomto vodorovném rozsahu (= rozsah zóny silnice),
    aby se měřil vždy stejný úsek silnice (širokoúhlý objektiv stlačuje okraje obrazu)."""
    lo, hi = (EDGE, 1 - EDGE) if not xrange else (max(EDGE, xrange[0]), min(1 - EDGE, xrange[1]))
    pts = [p for p in path if lo <= p[0] <= hi]
    if len(pts) < MIN_POINTS:
        return None
    span = pts[-1][2] - pts[0][2]
    if span < MIN_SPAN:
        return None
    slopes = []
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            dt = pts[j][2] - pts[i][2]
            if dt > 0.02:
                slopes.append((pts[j][0] - pts[i][0]) / dt)
    if not slopes:
        return None
    slope = median(slopes)
    # jak moc se jednotlivé sklony liší od mediánu (pro informaci o kvalitě)
    spread = median([abs(s - slope) for s in slopes]) / abs(slope) if slope else None
    return {"raw": abs(slope), "n": len(pts), "span": span, "spread": spread}


def to_json(path) -> str:
    return json.dumps([[round(x, 4), round(y, 4), round(t, 3)] for x, y, t in path])


def from_json(text) -> list:
    try:
        return [tuple(p) for p in json.loads(text or "[]")]
    except (TypeError, ValueError):
        return []
