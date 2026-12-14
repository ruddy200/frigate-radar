"""Detekce osob (YOLOX, ONNX na CPU) a rozkostičkování v GDPR kopii fotky.

Běží jen nad uloženými snapshoty (jedna fotka na průjezd), v jednom vlákně
a s jedním CPU vláknem pro ONNX, takže stroj prakticky nezatíží.
"""
import logging
import os
import queue
import threading

import numpy as np
from PIL import Image, ImageFilter

from . import db

log = logging.getLogger("anon")

MODEL_PATH = os.environ.get("PERSON_MODEL", "/models/yolox_s.onnx")
THREADS = int(os.environ.get("DETECT_THREADS", "1"))


class PersonDetector:
    def __init__(self):
        self.sess = None
        self.lock = threading.Lock()

    def _load(self):
        if self.sess is None:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = THREADS
            so.inter_op_num_threads = 1
            self.sess = ort.InferenceSession(MODEL_PATH, so, providers=["CPUExecutionProvider"])
            inp = self.sess.get_inputs()[0]
            self.input_name = inp.name
            self.in_h, self.in_w = int(inp.shape[2]), int(inp.shape[3])
            log.info("Model osob načten: %s (%dx%d)", MODEL_PATH, self.in_w, self.in_h)

    @property
    def available(self) -> bool:
        return os.path.exists(MODEL_PATH)

    def detect(self, img: Image.Image, thr: float):
        """Vrátí [(x1, y1, x2, y2, score)] osob v pixelech originálu."""
        with self.lock:
            self._load()
            w, h = img.size
            r = min(self.in_w / w, self.in_h / h)
            nw, nh = int(w * r), int(h * r)
            canvas = np.full((self.in_h, self.in_w, 3), 114, dtype=np.uint8)
            canvas[:nh, :nw] = np.asarray(img.convert("RGB").resize((nw, nh), Image.BILINEAR))[..., ::-1]  # BGR
            x = canvas.transpose(2, 0, 1)[None].astype(np.float32)
            out = self.sess.run(None, {self.input_name: x})[0][0]

        # dekódování YOLOX výstupu (grid + stride)
        grids, strides = [], []
        for s in (8, 16, 32):
            hs, ws = self.in_h // s, self.in_w // s
            xv, yv = np.meshgrid(np.arange(ws), np.arange(hs))
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((hs * ws, 1), s))
        grids = np.concatenate(grids)
        strides = np.concatenate(strides)
        xy = (out[:, :2] + grids) * strides
        wh = np.exp(out[:, 2:4]) * strides
        scores = out[:, 4] * out[:, 5]          # objectness * P(person); třída 0 = person
        keep = scores > thr
        if not keep.any():
            return []
        xy, wh, scores = xy[keep], wh[keep], scores[keep]
        boxes = np.concatenate([xy - wh / 2, xy + wh / 2], 1) / r
        idx = _nms(boxes, scores, 0.45)
        res = []
        for i in idx:
            x1, y1, x2, y2 = boxes[i]
            res.append((max(0, x1), max(0, y1), min(w, x2), min(h, y2), float(scores[i])))
        return res


def _nms(boxes, scores, iou):
    order = scores.argsort()[::-1]
    keep = []
    while order.size:
        i = order[0]
        keep.append(i)
        xx1 = np.maximum(boxes[i, 0], boxes[order[1:], 0])
        yy1 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
        xx2 = np.minimum(boxes[i, 2], boxes[order[1:], 2])
        yy2 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
        inter = np.maximum(0, xx2 - xx1) * np.maximum(0, yy2 - yy1)
        area = lambda b: (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])  # noqa: E731
        ov = inter / (area(boxes[[i]])[0] + area(boxes[order[1:]]) - inter + 1e-9)
        order = order[1:][ov < iou]
    return keep


def anonymize(img: Image.Image, boxes, s: dict) -> Image.Image:
    img = img.convert("RGB").copy()
    W, H = img.size
    pad = float(s["anon_padding"]) / 100
    for x1, y1, x2, y2, _ in boxes:
        bw, bh = x2 - x1, y2 - y1
        box = (int(max(0, x1 - bw * pad)), int(max(0, y1 - bh * pad)),
               int(min(W, x2 + bw * pad)), int(min(H, y2 + bh * pad)))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            continue
        region = img.crop(box)
        mode = s["anon_mode"]
        if mode == "black":
            region = Image.new("RGB", region.size, (0, 0, 0))
        elif mode == "blur":
            region = region.filter(ImageFilter.GaussianBlur(max(6, min(region.size) / 6)))
        else:
            b = max(4, int(s["anon_block"]))
            small = region.resize((max(1, region.width // b), max(1, region.height // b)), Image.BILINEAR)
            region = small.resize(region.size, Image.NEAREST)
        img.paste(region, box)
    return img


detector = PersonDetector()
_q: "queue.Queue[int]" = queue.Queue()


def gdpr_rel(photo_rel: str) -> str:
    return photo_rel[:-4] + ".gdpr.jpg"


def process(pid: int):
    """Vytvoří GDPR kopii pro průjezd pid (podle aktuálního nastavení)."""
    c = db.conn()
    row = c.execute("SELECT id, photo FROM passes WHERE id = ?", (pid,)).fetchone()
    if not row or not row["photo"]:
        return
    s = db.get_settings()
    src = os.path.join(db.SNAP_DIR, row["photo"])
    if not os.path.exists(src):
        return
    rel = gdpr_rel(row["photo"])
    dst = os.path.join(db.SNAP_DIR, rel)
    if not s["anon_enabled"] or not detector.available:
        if os.path.exists(dst):
            os.remove(dst)
        c.execute("UPDATE passes SET photo_gdpr = NULL, persons = NULL WHERE id = ?", (pid,))
    else:
        img = Image.open(src).convert("RGB")
        boxes = detector.detect(img, float(s["anon_threshold"]))
        if boxes:
            anonymize(img, boxes, s).save(dst, "JPEG", quality=90)
            c.execute("UPDATE passes SET photo_gdpr = ?, persons = ? WHERE id = ?", (rel, len(boxes), pid))
            log.info("Průjezd %s: zakryto osob: %d", pid, len(boxes))
        else:
            if os.path.exists(dst):
                os.remove(dst)
            # nikdo vidět není -> GDPR verze = originál, žádná kopie navíc
            c.execute("UPDATE passes SET photo_gdpr = photo, persons = 0 WHERE id = ?", (pid,))
    c.commit()
    from . import groups
    groups.bump()
    for d in (db.CACHE_DIR, db.THUMB_DIR):
        try:
            os.remove(os.path.join(d, f"{pid}.jpg"))
        except OSError:
            pass


def enqueue(pid: int):
    _q.put(pid)


def low_priority(n: int = 10):
    """Sníží prioritu aktuálního vlákna (Linux: nice platí pro vlákno a dědí ho vlákna, která vytvoří –
    i výpočetní vlákna ONNX). Frigate a go2rtc pak mají přednost a živý obraz se netrhá."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), n)
    except (AttributeError, OSError):
        pass


def worker():
    low_priority(int(os.environ.get("RADAR_NICE", "10")))
    if not detector.available:
        log.warning("Model %s nenalezen – anonymizace osob nebude fungovat", MODEL_PATH)
    while True:
        pid = _q.get()
        try:
            process(pid)
        except Exception:  # noqa: BLE001
            log.exception("Anonymizace průjezdu %s selhala", pid)


def reprocess_all():
    ids = [r[0] for r in db.conn().execute("SELECT id FROM passes WHERE photo IS NOT NULL ORDER BY ts DESC")]
    for i in ids:
        enqueue(i)
    return len(ids)


def queue_size() -> int:
    return _q.qsize()
