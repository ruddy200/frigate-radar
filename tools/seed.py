"""Naplní DB simulovanými průjezdy přes skutečnou ingest logiku (stejné payloady jako Frigate MQTT).
Použití v kontejneru:  python -m tools.seed [počet_dní]   (FRIGATE_URL musí ukazovat na fake_frigate)"""
import random
import sys
import threading
import time
import uuid

from app import anonymize, db
from app.ingest import Ingestor

days = int(sys.argv[1]) if len(sys.argv) > 1 else 10
db.init()
threading.Thread(target=anonymize.worker, daemon=True).start()
ing = Ingestor()
random.seed(1)
now = time.time()
n = 0
for d in range(days, -1, -1):
    for _ in range(random.randint(25, 70)):
        # víc aut ráno a odpoledne
        hour = random.choices(range(24), weights=[1,1,1,1,2,4,9,14,10,7,6,6,7,7,8,11,13,12,9,6,4,3,2,1])[0]
        ts = now - d * 86400
        ts = ts - (ts % 86400) + hour * 3600 + random.randint(0, 3599) - 3600
        if ts > now:
            continue
        eid = f"{ts:.6f}-{uuid.uuid4().hex[:6]}"
        speed = max(8, random.gauss(46 if hour not in (7, 8, 16, 17) else 41, 9))
        if random.random() < 0.03:
            speed = random.uniform(70, 95)
        left = random.random() < 0.5
        label = random.choices(["car", "truck", "motorcycle", "bus"], [85, 8, 5, 2])[0]
        base = {"id": eid, "camera": "pozemek", "label": label, "start_time": ts, "top_score": random.uniform(.7, .95),
                "entered_zones": ["silnice"], "false_positive": False, "velocity_angle": 180 if left else 0,
                "path_data": [[[0.9 if left else 0.1, 0.35], ts], [[0.1 if left else 0.9, 0.36], ts + 2]]}
        ing.handle({"type": "update", "after": {**base, "current_estimated_speed": speed * 1.07}})
        ing.handle({"type": "end", "after": {**base, "average_estimated_speed": speed, "end_time": ts + 3}})
        n += 1
print(f"vloženo {n} průjezdů, čekám na stažení fotek a anonymizaci…")
time.sleep(3)
while anonymize.queue_size() or threading.active_count() > 2:
    time.sleep(1)
time.sleep(2)
print("hotovo")
