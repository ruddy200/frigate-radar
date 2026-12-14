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
        dirn = "R2L" if left else "L2R"
        # cam2 zachytí ~90 % aut, cam1 ~70 %; cam1 vidí auto o ~2 s dřív/později podle směru
        shots = []
        if random.random() < 0.9:
            shots.append(("cam2hq", 0.0, 1.0))
        if random.random() < 0.7 or not shots:
            shots.append(("cam1hq", (-2.0 if left else 2.0) + random.uniform(-0.6, 0.6), random.uniform(0.95, 1.08)))
        for cam, dt, bias in shots:
            t0 = ts + dt
            ceid = f"{t0:.6f}-{cam}-{uuid.uuid4().hex[:4]}"
            sp = speed * bias + random.uniform(-1.5, 1.5)
            if cam == "cam1hq":
                sp = speed * random.uniform(2.0, 5.0)     # Frigate na cam1 ujíždí (špatná zóna)
            # dráha: x se mění úměrně skutečné rychlosti (k = km/h na šířku obrazu/s), y poskakuje (plot),
            # občas jeden skok rámečku (túje)
            k_true = {"cam2hq": 92.0, "cam1hq": 77.0}[cam]
            vx = speed / k_true * (-1 if left else 1)
            x, tt, path = (0.85 if left else 0.15), t0, []
            while 0.05 < x < 0.95:
                yj = 0.3 + random.uniform(-0.02, 0.02)
                if random.random() < 0.1:
                    yj += 0.05
                path.append([[round(x + random.uniform(-0.004, 0.004), 4), round(yj, 4)], tt])
                dt = random.choice([0.1, 0.12, 0.2])
                tt += dt
                x += vx * dt
            base = {"id": ceid, "camera": cam, "label": label, "start_time": t0, "end_time": tt,
                    "top_score": random.uniform(.7, .95), "entered_zones": ["silnice"], "false_positive": False,
                    "velocity_angle": 180 if left else 0, "path_data": path}
            ing.handle({"type": "update", "after": {**base, "current_estimated_speed": sp * 1.07}})
            ing.handle({"type": "end", "after": {**base, "average_estimated_speed": sp}})
        n += 1
print(f"vloženo {n} průjezdů, čekám na stažení fotek a anonymizaci…")
time.sleep(3)
while anonymize.queue_size() or threading.active_count() > 2:
    time.sleep(1)
time.sleep(2)
print("hotovo")
