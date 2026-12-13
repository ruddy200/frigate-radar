# frigate-radar

Malý kontejner, který z Frigate (MQTT) sbírá průjezdy aut s odhadnutou rychlostí, ukládá ke každému fotku
a dává k tomu webové rozhraní: přehled, procházení průjezdů, statistiky (den / týden / měsíc / hodina / den v týdnu),
nastavení overlaye do fotek a export balíku pro město.

- **Žádná zátěž na video**: Frigate (s Coralem) detekuje a počítá rychlost, tahle služba jen poslouchá MQTT
  a stáhne jednu fotku na auto.
- **GDPR**: na každé fotce se na CPU (YOLOX-S, ONNX, 1 vlákno, ~0,3–1,5 s na fotku) hledají osoby
  a v GDPR kopii se zakryjí (černý obdélník / kostičky / rozmazání).
- **Tři verze fotky**: originál, GDPR verze, GDPR verze s overlayem (rychlost, čas, místo, směr, značka limitu nebo vlastní obrázek).
- **Víc kamer**: když auto zachytí víc kamer (stejný směr, středy průjezdu blíž než nastavené okno),
  radar měření spojí do jednoho průjezdu. Statistiky počítají auto jednou, rychlost je průměr z kamer
  (nebo z preferované kamery). Každá kamera má vlastní kalibraci, špatně spárované měření jde v detailu odpojit.
- **Export pro město** (`📦 Balík pro město` ve Statistikách): ZIP s `prujezdy.csv`, `statistika_*.csv`, `souhrn.txt`
  a fotkami. Fotky jsou vždy jen GDPR verze, originály se nikdy neexportují.

## Požadavky na Frigate

Frigate 0.15+ s odhadem rychlosti v zóně (4 body + skutečné vzdálenosti v metrech):

```yaml
ui:
  unit_system: metric
cameras:
  pozemek:
    detect:
      fps: 10
    zones:
      silnice:
        coordinates: ...          # naklikat v UI
        distances: 30,6.5,30,6.5  # délky stran zóny v metrech
        objects: [car, motorcycle, bus, truck]
    snapshots:
      enabled: true
      required_zones: [silnice]
```

## Instalace

1. Zkopíruj složku `frigate-radar` vedle svého `docker-compose.yml` s Frigate.
2. Přidej službu podle `docker-compose.example.yml` (MQTT host, `FRIGATE_URL` na interní port 5000, heslo do webu).
3. `docker compose up -d --build frigate-radar`. Spouštěj jen tuhle službu, ne celý compose.
4. Otevři `http://<server>:8085`, v **Nastavení** zkontroluj název zóny, kamery a limit.

## Kalibrace

Projeď kolem několikrát známou rychlostí (tempomat/GPS) v obou směrech. Koeficient = skutečná ÷ naměřená
(průměr z jízd). Zadej ho v Nastavení: platí okamžitě i zpětně, surová data se nemění.

## Proměnné prostředí

| proměnná | výchozí | |
|---|---|---|
| `MQTT_HOST` / `MQTT_PORT` | `mosquitto` / `1883` | |
| `MQTT_USER` / `MQTT_PASSWORD` | – | |
| `MQTT_TOPIC_PREFIX` | `frigate` | |
| `FRIGATE_URL` | `http://frigate:5000` | odtud se stahují snapshoty |
| `WEB_USER` / `WEB_PASSWORD` | `admin` / – | prázdné heslo = web bez přihlášení |
| `TZ` | `Europe/Prague` | |
| `DETECT_THREADS` | `1` | CPU vlákna pro detekci osob |

Data (SQLite + fotky) jsou ve volume `/data`:
`speed.db`, `snapshots/RRRR/MM/DD/<event>.jpg` (originál) a `<event>.gdpr.jpg` (anonymizovaná kopie, vzniká jen když je někdo vidět).

## Lokální test bez Frigate

```bash
docker build -t frigate-radar:dev .
docker run -d --name fs-test -p 8085:8080 -e MQTT_DISABLED=1 -e FRIGATE_URL=http://127.0.0.1:5001 \
  -v $PWD/data:/data -v $PWD/tools:/srv/tools frigate-radar:dev
docker exec -d fs-test sh -c "cd /srv/tools && python fake_frigate.py testimg"   # potřebuje tools/testimg/{street.png,people.jpg}
docker exec fs-test python -m tools.seed 10                                     # 10 dní simulovaných průjezdů
```

## Omezení

- Rychlost je odhad. Po kalibraci počítej s chybou kolem ±3–5 km/h. Data jsou na statistiku, ne na pokuty.
- Když kontejner neběží, průjezdy z té doby se nezaznamenají (MQTT zprávy se nepřehrávají).
