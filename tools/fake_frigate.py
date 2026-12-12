"""Falešné Frigate API pro testování: /api/events/<id>/snapshot.jpg vrací testovací fotky.
Každá 4. fotka obsahuje lidi (people.jpg), ostatní jsou ulice s 'autem'."""
import hashlib
import io
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageDraw

IMG_DIR = sys.argv[1] if len(sys.argv) > 1 else "testimg"
street = Image.open(f"{IMG_DIR}/street.png").convert("RGB").resize((1280, 720))
people = Image.open(f"{IMG_DIR}/people.jpg").convert("RGB")


def make(eid: str) -> bytes:
    h = int(hashlib.md5(eid.encode()).hexdigest(), 16)
    if h % 4 == 0:
        img = Image.new("RGB", (1280, 720), (60, 60, 60))
        p = people.resize((540, 720))
        img.paste(p, (370, 0))
    else:
        img = street.copy()
        d = ImageDraw.Draw(img)
        x = 250 + h % 600
        col = [(180, 30, 30), (30, 60, 160), (220, 220, 220), (20, 20, 20)][h % 4]
        d.rounded_rectangle((x, 150, x + 170, 215), 14, fill=col)
        d.ellipse((x + 20, 200, x + 55, 235), fill=(10, 10, 10))
        d.ellipse((x + 115, 200, x + 150, 235), fill=(10, 10, 10))
    b = io.BytesIO()
    img.save(b, "JPEG", quality=88)
    return b.getvalue()


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        parts = self.path.split("?")[0].split("/")
        if len(parts) >= 5 and parts[1] == "api" and parts[2] == "events" and parts[4] == "snapshot.jpg":
            data = make(parts[3])
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


ThreadingHTTPServer(("0.0.0.0", 5001), H).serve_forever()
