# AFIR Runbook (`hal` / Raspberry Pi OS)

Schritt-für-Schritt-Anleitung für die Einrichtung und den laufenden Betrieb der
AFIR-Pipeline auf `hal` (Raspberry Pi OS 64-Bit mit Docker Compose).

Private Zugangsdaten und Rohdaten liegen immer **außerhalb** des
Git-Repositories:

- `~/docker/afir/secrets/` — Maschinenzertifikat, Schlüssel, private `.env` und
  persönliche Abo-Liste (`subscriptions.json`)
- `~/docker/afir/data/` auf der microSD und später `/srv/afir/` auf der SSD —
  Datenverzeichnis für Rohpakete (`raw/`), Zeiger und Endstände (`state/`)
  sowie die täglichen Auswertungen (`curated/`, `serving/`)

---

## 1. Maschinenzertifikat (mTLS)

**Aktueller Stand auf `hal`:** Das Maschinenzertifikat liegt bereits im
PEM-Format unter `~/docker/afir/secrets/` (`client.crt.pem`, `client.key.pem`,
`ca.pem`), das Passwort steht in der `.env`-Datei daneben. Das Zertifikat ist
gültig bis **29.11.2028**. Für die Erstinbetriebnahme ist hier nichts zu tun.

Das Ablaufdatum lässt sich jederzeit prüfen (`openssl x509` liest das Zertifikat
aus und gibt nur das Enddatum aus):

```bash
openssl x509 -in ~/docker/afir/secrets/client.crt.pem -noout -enddate
```

### Neues Zertifikat aus einer `.p12`-Datei umwandeln

Wenn das Zertifikat erneuert werden muss (z. B. vor dem 29.11.2028), die neue
`certificate.p12` in `~/docker/afir/secrets/` ablegen und die folgenden Schritte
ausführen.

In das Secrets-Verzeichnis wechseln (`cd` wechselt das aktuelle
Arbeitsverzeichnis):

```bash
cd ~/docker/afir/secrets
```

Das öffentliche Client-Zertifikat aus der `.p12`-Datei herausziehen
(`-clcerts -nokeys` schreibt nur das Zertifikat ohne privaten Schlüssel in
`client.crt.pem`; OpenSSL fragt nach dem Import-Passwort):

```bash
openssl pkcs12 -in certificate.p12 -clcerts -nokeys -out client.crt.pem
```

Den privaten Schlüssel ohne Passphrase herausziehen (`-nocerts -nodes` schreibt
nur den Schlüssel unverschlüsselt in `client.key.pem`, damit der Collector ihn
beim Start ohne manuelle Eingabe lesen kann):

```bash
openssl pkcs12 -in certificate.p12 -nocerts -nodes -out client.key.pem
```

Falls OpenSSL 3 einen Fehler wegen veralteter Verschlüsselung meldet (z. B.
`unsupported`), bei beiden Befehlen `-legacy` ergänzen (`-legacy` aktiviert
ältere PKCS#12-Verfahren):

```bash
openssl pkcs12 -legacy -in certificate.p12 -clcerts -nokeys -out client.crt.pem
openssl pkcs12 -legacy -in certificate.p12 -nocerts -nodes -out client.key.pem
```

Zugriffsrechte für den privaten Schlüssel einschränken (`chmod 600` erlaubt nur
dem eigenen Benutzer Lesen und Schreiben; der Container läuft als UID `1000`,
wie der Standardbenutzer auf Raspberry Pi OS, und kann die Datei damit weiter
lesen):

```bash
chmod 600 ~/docker/afir/secrets/client.key.pem
```

Das neue Ablaufdatum zur Kontrolle anzeigen (`openssl x509` prüft, ob die neue
`client.crt.pem` lesbar und gültig ist):

```bash
openssl x509 -in ~/docker/afir/secrets/client.crt.pem -noout -enddate
```

Läuft der Collector bereits, den Container neu starten, damit er das neue
Zertifikat einliest (`restart` startet den Dienst sauber neu):

```bash
cd ~/code/charging-infrastructure-in-germany/etl/afir/deploy
docker compose --env-file ~/docker/afir/secrets/.env restart afir-collector
```

---

## 2. Repository aktualisieren, `.env` und Datenverzeichnis einrichten

### Repository auf `hal` aktualisieren

In den lokalen Checkout wechseln (Pfad anpassen, falls das Repository woanders
liegt):

```bash
cd ~/code/charging-infrastructure-in-germany
```

Die neuesten Änderungen vom Server holen (`git pull --ff-only` übernimmt neue
Commits sauber ohne automatischen Merge):

```bash
git pull --ff-only
```

### Neue Version einspielen, ohne den Push-Empfänger neu zu starten

Jeder Neustart von `afir-receiver` lässt mindestens eine Zustellung scheitern.
Die Mobilithek pausiert daraufhin **alle** Push-Abos, bis sie im Portal wieder
angestoßen werden (Abschnitt 4.6). Bei langer Pause verwirft sie Pakete: Am
09./10.12.2026 fehlten Tesla und Monta dadurch rund 15 h. Collector und
Tagesdienst dürfen jederzeit neu starten, der Empfänger nur, wenn es nötig ist.

Vor dem `git pull` den alten Stand merken (`git rev-parse HEAD` gibt den
aktuellen Commit aus):

```bash
ALT=$(git rev-parse HEAD)
git pull --ff-only
```

Prüfen, ob sich etwas geändert hat, das der Empfänger nutzt: sein Code, die
Rohdatenablage, die er mit dem Collector teilt, und die Deploy-Dateien (Image,
Compose). Keine Ausgabe heißt: Der Empfänger muss nicht neu starten.

```bash
git diff --stat "$ALT"..HEAD -- etl/afir/receiver etl/afir/collector/client.py etl/afir/collector/raw.py etl/afir/collector/fetchlog.py etl/afir/collector/config.py etl/afir/parser/connection_check.py etl/afir/deploy/Dockerfile etl/afir/deploy/Dockerfile.dockerignore etl/afir/deploy/docker-compose.yml pyproject.toml uv.lock
```

**Ohne Ausgabe:** Nur Collector und Tagesdienst neu bauen und starten
(`--no-deps` startet keine abhängigen Dienste mit, der Empfänger läuft
unverändert weiter):

```bash
cd etl/afir/deploy
docker compose --env-file ~/docker/afir/secrets/.env up -d --build --no-deps afir-collector afir-daily
```

`--build` baut dabei das gemeinsame Image `afir-pipeline:local` neu. Der
laufende Empfänger behält sein altes Image, bis er neu erstellt wird. Das ist
gewollt. `docker compose ps` zeigt ihn danach weiter als `Up … (healthy)` mit
der alten Laufzeit.

**Mit Ausgabe** (oder bei einer geänderten `.env`, die der Empfänger liest):
Den Empfänger zusammen mit den anderen Diensten neu erstellen und **direkt
danach** die Push-Abos wieder anstoßen (Checkliste in Abschnitt 4.6):

```bash
cd etl/afir/deploy
docker compose --env-file ~/docker/afir/secrets/.env up -d --build afir-collector afir-daily afir-receiver
```

Einen solchen Deploy möglichst bündeln und nicht nachts einspielen, damit die
Checkliste gleich folgen kann.

### Datenverzeichnis auf der SSD anlegen

Für die erste Inbetriebnahme auf der microSD gilt der folgende Abschnitt.

Das Datenverzeichnis `/srv/afir` anlegen (`sudo mkdir -p` erstellt den Ordner
mit Administratorrechten, ohne Fehler falls er schon existiert):

```bash
sudo mkdir -p /srv/afir
```

Den Besitzer auf den eigenen Benutzer setzen (`sudo chown` übergibt den Ordner
an deinen Benutzer mit UID `1000`, damit der Docker-Container darin schreiben
darf):

```bash
sudo chown "$USER:$USER" /srv/afir
```

### Übergangsbetrieb auf der microSD

Bis zum Einbau der NVMe-SSD (#62) liegen die Daten für etwa vier Wochen in
`~/docker/afir/data` (#91). Das Verzeichnis als eigener Benutzer anlegen und
den absoluten Pfad ausgeben.

```bash
mkdir -p ~/docker/afir/data
echo "$HOME/docker/afir/data"
```

Den ausgegebenen Pfad in der privaten `.env` als `AFIR_HOST_DATA_DIR`
eintragen und die Werte aus `.env.example` übernehmen.

```dotenv
AFIR_RAW_RETENTION_DAYS=7
AFIR_MIN_FREE_GB=20
AFIR_DAILY_MIN_FREE_GB=5
```

Der Tagesdienst löscht bereits aufbereitete Rohdaten, die älter als sieben
Tage sind. Unter 20 GiB freiem Speicher setzt der Collector das Schreiben
von Rohdaten aus, der Tagesdienst baut weiter Tage bis 5 GiB. So kann die
Aufbewahrung wieder Platz schaffen. [Speicher im Blick behalten](#6-speicher-im-blick-behalten)

Beim SSD-Umzug im Deploy-Verzeichnis die Namen der laufenden AFIR-Dienste
notieren und die Dienste anhalten.

```bash
docker compose --env-file ~/docker/afir/secrets/.env ps --status running --services
docker compose --env-file ~/docker/afir/secrets/.env stop
```

Das Datenverzeichnis nach `/srv/afir` verschieben. In der privaten `.env`
`AFIR_HOST_DATA_DIR=/srv/afir` und `AFIR_RAW_RETENTION_DAYS=14` setzen.
Die zuvor aktiven Dienste mit `up -d` und den notierten Dienstnamen starten.
Compose erstellt die Container mit dem SSD-Mount und der neuen Aufbewahrung
neu. Das Beispiel startet Collector und Tagesdienst.

```bash
docker compose --env-file ~/docker/afir/secrets/.env up -d afir-collector afir-daily
```

Die folgenden Pfadbeispiele verwenden `/srv/afir`. Auf der microSD dafür
`~/docker/afir/data` einsetzen.

### Private `.env`-Datei aus `.env.example` anlegen

In das Deploy-Verzeichnis wechseln (`cd` geht in den Ordner mit
`docker-compose.yml` und `.env.example`):

```bash
cd ~/code/charging-infrastructure-in-germany/etl/afir/deploy
```

Falls `~/docker/afir/secrets/.env` noch **nicht** existiert, die Vorlage dorthin
kopieren (`cp -n` kopiert nur, wenn die Zieldatei noch nicht vorhanden ist, und
überschreibt niemals eine bestehende `.env`):

```bash
cp -n .env.example ~/docker/afir/secrets/.env
```

Falls `~/docker/afir/secrets/.env` bereits existiert, die fehlenden Variablen
aus `.env.example` im Editor ergänzen und vorhandene Zugangsdaten beibehalten.

Den genauen absoluten Pfad zum Secrets-Ordner ausgeben lassen (Docker Compose
löst `~` in `.env`-Dateien nicht auf; diesen Pfad gleich für
`AFIR_HOST_SECRETS_DIR` verwenden):

```bash
echo "$HOME/docker/afir/secrets"
```

Die `.env`-Datei im Editor öffnen (`nano` öffnet die Datei im Terminal;
speichern mit `Strg+O` und `Enter`, beenden mit `Strg+X`):

```bash
nano ~/docker/afir/secrets/.env
```

Dort diese Variablen setzen bzw. prüfen:

- **Host-Pfade (Pflicht, absolut ohne `~`)**
  - `AFIR_HOST_DATA_DIR` auf den absoluten Pfad zu `~/docker/afir/data` für
    die microSD oder `/srv/afir` für die SSD setzen.
  - `AFIR_HOST_SECRETS_DIR=/home/<benutzer>/docker/afir/secrets` (Ausgabe von
    `echo` oben einsetzen)
- Für den Collector gelten `AFIR_BASE_URL`, `AFIR_POLL_SECONDS`
  (Standard `30`), `AFIR_MAX_PACKAGES_PER_DRAIN` (Standard `500`),
  `AFIR_CURSOR_MAX_AGE_MIN` (Standard `60`), `AFIR_MIN_FREE_GB` (Standard
  `10`, für die microSD `20`) und `AFIR_REQUEST_TIMEOUT_SECONDS` (Standard
  `60`, Timeout je Mobilithek-Request; ein ungültiger Wert beendet den
  Collector beim Start mit einer Fehlermeldung, die den Variablennamen nennt). Der Tagesdienst hat mit `AFIR_DAILY_MIN_FREE_GB`
  (Standard `5`) eine eigene, niedrigere Grenze (siehe Abschnitt 6).
- Der Tagesdienst verwendet `AFIR_RAW_RETENTION_DAYS` (Standard `14`, für die microSD
  `7`) und `AFIR_EVENTS_RETENTION_DAYS` (Standard leer). [Aufbewahrung](#aufbewahrung)
- **Push-Empfänger:** `AFIR_PUSH_TOKEN` (nur nötig, wenn `afir-receiver`
  genutzt wird; siehe Abschnitt 4). Optional `AFIR_PUSH_STALL_MINUTES`
  (Standard `15`), `AFIR_PUSH_STALL_REMIND_HOURS` (Standard `6`) sowie
  `AFIR_ALERT_TELEGRAM_BOT_TOKEN` und `AFIR_ALERT_TELEGRAM_CHAT_ID` für den
  Stillstands-Wächter (#153).
- **Cloudflare R2 (für den Tagesdienst #88/#94):** `AFIR_R2_ENDPOINT`,
  `AFIR_R2_BUCKET`, `AFIR_R2_ACCESS_KEY_ID`, `AFIR_R2_SECRET_ACCESS_KEY`
  eintragen (für den reinen Collector-Betrieb können sie zunächst leer bleiben).
- **BNetzA-Verknüpfung (optional):** `afir-daily` bekommt von Compose keine
  `R2_*`-Variablen. Ohne sie bleiben `bnetza_ladestation_id`,
  `bnetza_ladepunkt_id`, `match_method` und `match_distance_m` in `afir_sites`
  leer und `station_id_bnetza_pct` im Qualitätsbericht ist `NULL`; die
  Kreiszuordnung (`ags`) ist davon nicht betroffen. Soll das Register gelesen
  werden, einen **lesenden** Token als `R2_ENDPOINT`, `R2_BUCKET`,
  `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` in die `.env` eintragen und die
  vier Variablen im Dienst `afir-daily` von `docker-compose.yml` ergänzen.

Zugriffsrechte der `.env`-Datei einschränken (`chmod 600` schützt Passwörter,
Token und R2-Schlüssel vor anderen Benutzern):

```bash
chmod 600 ~/docker/afir/secrets/.env
```

### Persönliche Abo-Liste anlegen

Falls `~/docker/afir/secrets/subscriptions.json` noch nicht existiert, die
Vorlage dorthin kopieren (`cp -n` überschreibt keine vorhandene Datei):

```bash
cp -n subscriptions.example.json ~/docker/afir/secrets/subscriptions.json
```

Die Datei öffnen und die eigenen Mobilithek-Abos eintragen (`nano` bearbeitet
die JSON-Liste; jede `subscription_id` darf nur Ziffern enthalten, `kind` ist
`stat` oder `dyn`, `mode` ist `pull` oder `push`):

```bash
nano ~/docker/afir/secrets/subscriptions.json
```

---

## 3. Collector bauen, testen und starten (`afir-collector`)

Alle `docker compose`-Befehle werden im Verzeichnis `etl/afir/deploy/` mit
`--env-file ~/docker/afir/secrets/.env` ausgeführt.

In das Deploy-Verzeichnis wechseln (`cd` stellt sicher, dass Docker Compose die
`docker-compose.yml` findet):

```bash
cd ~/code/charging-infrastructure-in-germany/etl/afir/deploy
```

### Image bauen

Das Container-Image bauen (`docker compose build` erstellt das lokale Image
`afir-pipeline:local` mit Python und allen Abhängigkeiten):

```bash
docker compose --env-file ~/docker/afir/secrets/.env build
```

### Kreis-Shapefile für den Tagesdienst

Compose bindet das VG250-Verzeichnis aus dem Checkout schreibgeschützt in
`afir-daily` ein. Fehlt es im Checkout, legt Compose ein leeres Verzeichnis
an, damit der Tagesdienst starten und die fehlende Datei melden kann. Die
Kreiszuordnung liest `VG250_KRS.shp` samt `.shx`, `.dbf`, `.prj` und `.cpg`
aus diesem Verzeichnis.

Vor der Inbetriebnahme die Lesbarkeit aller Komponenten im Container prüfen.

```bash
docker compose --env-file ~/docker/afir/secrets/.env run --rm afir-daily sh -ec '
  cd /app/02_data/02_meta_data/vg250_01-01.gk3.shape.ebenen/vg250_ebenen_0101
  for suffix in shp shx dbf prj cpg; do
    file="VG250_KRS.$suffix"
    if ! test -f "$file" || ! test -r "$file"; then
      printf "%s fehlt oder ist nicht lesbar\n" "$file" >&2
      exit 1
    fi
  done
'
```

Bei der ersten fehlenden oder unlesbaren Komponente protokolliert der
Tagesdienst beim Start `Cannot read district shapefile` als `WARNING` mit
dem betroffenen Pfad und läuft weiter. Fehlt `VG250_KRS.shp`, bleiben `ags`,
`kreis` und `bundesland` leer. Eine leere `afir_kreis_day.parquet` verhindert
den Upload der Serving-Dateien. Eine fehlende `.shx` löst bei der
Kreiszuordnung einen Lesefehler aus. Der Tagesdienst bricht das Nachholen
ab und protokolliert `Build of YYYY-MM-DD failed`. Bei der Startwarnung
die VG250-Dateien im Checkout und ihre Leserechte prüfen.

### Erster Test mit genau einem Durchgang (`--once`)

Einen einzelnen Abrufdurchgang direkt im Terminal testen (`run --rm` startet den
Collector einmal mit `--once`, zeigt die Ausgabe sofort an und entfernt den
Test-Container danach automatisch):

```bash
docker compose --env-file ~/docker/afir/secrets/.env run --rm afir-collector python -m etl.afir.collector.main --once
```

Prüfen, ob Zeiger und erste Rohdaten geschrieben wurden (`ls -la` listet die
angelegten Dateien mit Zeitstempel auf):

```bash
ls -la /srv/afir/state /srv/afir/raw/afir
```

### Dauerbetrieb starten und Logs verfolgen

Nur den Pull-Collector im Hintergrund starten (`up -d afir-collector` startet
den Dienst als Hintergrundprozess; er läuft nach einem Neustart von `hal`
automatisch wieder an):

```bash
docker compose --env-file ~/docker/afir/secrets/.env up -d afir-collector
```

Wenn `AFIR_PUSH_TOKEN` gesetzt ist und Pull-Collector **und** Push-Empfänger
gemeinsam laufen sollen, beide Dienste nennen. Ein `up -d` ohne Dienstnamen
startet auch `afir-daily`, und der gehört erst nach dem Nachrechnen älterer
Tage gestartet (Abschnitt 5):

```bash
docker compose --env-file ~/docker/afir/secrets/.env up -d afir-collector afir-receiver
```

Prüfen, ob die Container laufen (`ps` zeigt Status und Laufzeit aller
AFIR-Container an):

```bash
docker compose --env-file ~/docker/afir/secrets/.env ps
```

Die laufenden Logs des Collectors mitlesen (`logs -f` zeigt neue Einträge live
an; mit `Strg+C` beendest du nur die Anzeige, der Collector läuft weiter):

```bash
docker compose --env-file ~/docker/afir/secrets/.env logs -f afir-collector
```

Den Collector bei Bedarf sauber anhalten (`stop` beendet laufende Pakete noch
ordentlich und sichert Zeiger und Abrufprotokoll):

```bash
docker compose --env-file ~/docker/afir/secrets/.env stop afir-collector
```

### Abruf abstimmen: Timeout und Paketlimit

Zwei Werte bestimmen, wie lange ein Durchgang dauert (#143):

- `AFIR_REQUEST_TIMEOUT_SECONDS` (Standard 60): wie lange ein einzelner
  Request höchstens dauern darf. 2–4 % der Mobilithek-Antworten brauchen
  20–33 s. Mit 20 s endete jeder zweite dynamische Drain mit einem Timeout.
- `AFIR_MAX_PACKAGES_PER_DRAIN` (Standard 40): wie viele Pakete ein Abo je
  Durchgang höchstens holt. Viele Betreiber liefern laufend neue Pakete, ihr
  Drain endet praktisch nie mit 304. Erst das Paketlimit beendet ihn.

Beides hängt zusammen. Früher hat der kurze Timeout die langen Drains
zufällig abgebrochen. Mit 60 s liefen die Dauer-Lieferanten bis 500 Pakete
durch, und ein Durchgang dauerte 79 Minuten. Jedes Abo kam nur noch etwa
einmal pro Stunde dran, 14 Zeiger wurden wegen `AFIR_CURSOR_MAX_AGE_MIN`
(60 min) zurückgesetzt. Das Limit 40 beendet die langen Drains planbar, ein
Durchgang dauert dann etwa 10 Minuten. `limit` im Abrufprotokoll ist kein
Fehler: der Zeiger ist nach jedem Paket gespeichert, der nächste Durchgang
holt ab dort weiter.

Messung auf `hal` am 04.12.2026 (45 dynamische Pull-Abos, 4 Worker,
Abrufprotokoll und Rohdaten):

| | 20 s / 500 | 60 s / 500 | 60 s / 40 |
|---|---|---|---|
| Zeitraum (UTC) | 09:00–11:02 | 11:35–13:00 | 13:01–14:02 |
| Durchgänge | 18 | 2 | 5 |
| Durchgangsdauer Median / Max | 5 / 12 min | 79 min | 10 / 12 min |
| Dynamische Drains mit Timeout | 50 % | 0 % | 0 % |
| … mit 304 / 204 | 46 % / 4 % | 75 % / 4 % | 64 % / 4 % |
| … mit `limit` | 0 % | 22 % | 31 % |
| Zeiger-Resets | 0 | 14 | 22 im ersten Durchgang nach dem Neustart, danach 0 |
| Dynamische Pakete pro Minute | 56 | 69 | 66 |
| Rückstand Tesla (`Last-Modified` → Abruf, zuletzt) | 160 min | 223 min | 329 min |
| Rückstand Monta (zuletzt) | 13 min | 77 min | 69 min |

Ergebnis: 60 s und 40 Pakete sind die Standardwerte. Der Durchgang ist kurz
und gleichmäßig, es gibt keine Timeouts und im laufenden Betrieb keine
Zeiger-Resets. Der Durchsatz bleibt aber bei etwa 65–70 Paketen pro Minute,
weil 4 Worker mit im Mittel etwa 3,5 s je Request nicht mehr schaffen. Das
Paketlimit verteilt den Durchsatz nur gerechter. Tesla liefert mehr, als der
Pull-Abruf holen kann, und fällt weiter zurück. Monta ist knapp. Für solche
Betreiber ist Push (#96) der Weg; mehr Worker wären ein eigener Test
(Risiko: 404 wegen Zugriffslimit).

Werte ändern: in der privaten `.env` setzen und nur den Collector neu
erstellen. `restart` liest die `.env` nicht neu ein, deshalb `up -d`:

```bash
docker compose --env-file ~/docker/afir/secrets/.env up -d --no-deps afir-collector
```

Die erste Logzeile `AFIR collector started (...)` zeigt
`max_packages_per_drain` und `request_timeout_seconds`. Ein kleineres Limit
verkürzt den Durchgang kaum: die übrigen Abos brauchen zusammen schon einige
Minuten. Ein größeres Limit verlängert ihn ungefähr linear. Es muss deutlich
unter `AFIR_CURSOR_MAX_AGE_MIN` bleiben.

### Stand auf `hal` (17.12.2026)

- Deploy vom Branch `agents/afir`, Checkout `~/docker/afir/repo`.
- Übergangsbetrieb auf der microSD (Datenverzeichnis `~/docker/afir/data`,
  [siehe oben](#übergangsbetrieb-auf-der-microsd)):
  `AFIR_RAW_RETENTION_DAYS=7`, `AFIR_MIN_FREE_GB=20`,
  `AFIR_DAILY_MIN_FREE_GB=5`.
- `AFIR_REQUEST_TIMEOUT_SECONDS=60`, `AFIR_MAX_PACKAGES_PER_DRAIN=40`.
- DNS: Der Host fragt Pi-hole. Fällt Pi-hole aus, lösen Container im
  Bridge-Netz keine Namen mehr auf. Ein host-eigenes
  `compose.override.yml` außerhalb des Repos (per `COMPOSE_FILE` in der
  privaten `.env` eingebunden) setzt für die AFIR-Dienste den Router als
  DNS-Server. Das Image wird bei Bedarf mit `docker build --network host`
  gebaut.
- Pi-hole lief vom 03.12. bis 04.12.2026 nicht (Portkonflikt 443 mit
  Tailscale, behoben). Das DNS-Override bleibt als Absicherung.
- Push über Tailscale Funnel (#95, #147) läuft seit 09./10.12.2026 für die
  dynamischen Abos von Tesla, EnBW und Monta. Alle anderen Abos laufen per
  Pull. Entscheidung, Messwerte und Reihenfolge:
  [Push-Entscheidung](../docs/afir-push-entscheidung-2026-12-04.md).
- R2-Upload läuft (Stand 17.12.2026). Der Tagesdienst lädt nach jedem Lauf
  `afir/afir_kreis_day.parquet` und `afir/afir_operator_day.parquet` in den
  Bucket des Dashboards (Metadaten `datenstand` = letzter Tag). Beide Dateien
  enthalten die ganze Historie ab 04.12.2026 und werden jede Nacht komplett
  überschrieben. `publish.py` bricht ab, wenn die neue Datei weniger Tage,
  Kreise oder Betreiber hat als das Objekt in R2. Die einzige Kopie der
  Historie liegt unter `curated/afir_daily/` auf `hal` (Backup: #62).
- Tagesdienst auf der microSD: Der 10.12.2026 (430.302 Pakete, 1.125.246
  Events, 204.811 Ladepunkte, mittlere Abdeckung 91 %) brauchte 54 min
  (`duration=3263s`).
- Die Abdeckung von SMATRICS, Grid & Co und Volkswagen ist aus Gründen beim
  Betreiber niedrig, siehe
  [Befund vom 11.12.2026](../docs/afir-abdeckung-befund-2026-12-11.md) (#155).
- Persistentes Journal eingeschaltet, automatischer Neustart von
  Unattended-Upgrades noch aktiv (23:55), siehe
  [Neustarts von `hal`](#neustarts-von-hal).
- Datenmenge am 04.12.2026 um 14 Uhr UTC: 144 MB im Datenverzeichnis nach
  etwa fünf Stunden Betrieb.

---

## 4. Push-Empfänger (`afir-receiver`)

Der Dienst `afir-receiver` nimmt dynamische Pakete entgegen, die die Mobilithek
per HTTPS-Push über Tailscale Funnel (#95, Entscheidung in
[`docs/afir-push-entscheidung-2026-12-04.md`](../docs/afir-push-entscheidung-2026-12-04.md)) schickt. Der Container ist im
internen Docker-Netz unter `http://afir-receiver:8080` und auf dem Host nur
unter `127.0.0.1:8080` (`AFIR_RECEIVER_HOST_PORT`) erreichbar, nicht im LAN.

### 1. Geheimen Token erzeugen

Einen zufälligen Token für den Push-Pfad erzeugen (der Befehl gibt 48 zufällige
Hex-Zeichen aus):

```bash
openssl rand -hex 24
```

Den erzeugten Wert in der privaten `.env`-Datei außerhalb des Repositories
(z. B. `~/docker/afir/secrets/.env`) als `AFIR_PUSH_TOKEN=<Wert>` eintragen.
Diesen Token nie ins Git-Repository committen.

### 2. Push-Empfänger bauen und starten

Aus dem Verzeichnis `etl/afir/deploy/` mit der privaten `.env`-Datei starten
(`build` baut das gemeinsame Image, `up -d afir-receiver` startet den Dienst im
Hintergrund):

```bash
docker compose --env-file ~/docker/afir/secrets/.env build afir-receiver
docker compose --env-file ~/docker/afir/secrets/.env up -d afir-receiver
```

Prüfen, ob der Container läuft und der Healthcheck (`GET /health`) grün
(`healthy`) ist:

```bash
docker compose --env-file ~/docker/afir/secrets/.env ps
```

Live-Logs verfolgen (beenden mit `Strg+C`; der Token und Abo-IDs erscheinen
dort bewusst nicht):

```bash
docker compose --env-file ~/docker/afir/secrets/.env logs -f afir-receiver
```

### 2a. Pfad `/push` über Tailscale Funnel freigeben

Funnel muss für das Gerät in der Tailscale-Adminkonsole erlaubt sein (ist auf
`hal` der Fall). Nur den Pfad `/push` an den Empfänger weiterleiten
(`--bg` läuft dauerhaft im Hintergrund weiter, auch nach einem Neustart;
andere Pfade auf demselben Funnel bleiben unberührt):

```bash
tailscale funnel --bg --set-path /push http://127.0.0.1:8080/push
tailscale funnel status
```

Von außen testen (z. B. vom Handy ohne WLAN oder per `curl` von einem anderen
Rechner). Ein falscher Token muss 404 liefern:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://<host>.<tailnet>.ts.net/push/falsch
```

Mit dem echten Token und einem Fixture-Paket muss die Antwort 200 mit
`returnStatus` `ack` sein und eine Zeile in den Rohdaten landen
(`--compressed` entpackt die gzip-Quittung):

```bash
curl -s --compressed -X POST -H 'Content-Type: application/json' \
  --data-binary @etl/afir/tests/fixtures/<dynamisches-fixture>.json \
  "https://<host>.<tailnet>.ts.net/push/<AFIR_PUSH_TOKEN>"
```

Auf `hal` selbst löst `<host>.<tailnet>.ts.net` über MagicDNS auf die
Tailnet-Adresse auf; ein `curl` von dort testet dann nicht den Weg über das
Internet. Für einen echten Test von außen direkt auf `hal` die öffentliche
Funnel-Adresse per DNS-over-HTTPS holen und mit `--resolve` erzwingen:

```bash
H=<host>.<tailnet>.ts.net
IP=$(curl -s -H 'accept: application/dns-json' "https://1.1.1.1/dns-query?name=$H&type=A" \
  | python3 -c 'import json,sys;print([a["data"] for a in json.load(sys.stdin)["Answer"] if a["type"]==1][0])')
curl -s --resolve "$H:443:$IP" -o /dev/null -w '%{http_code}\n' -X POST "https://$H/push/falsch"
```

Das Fixture-Paket landet unter `raw/afir/dyn/offer_id=unknown/` (bzw. beim
passenden Angebot, wenn die URL eine echte `<subscription_id>` enthält). Nach
dem Test wieder löschen, sonst geht es in die Tagesaggregation ein.

Freigabe wieder entfernen: `tailscale funnel --set-path /push off`.
Den Tailnet-Namen und den Token nie ins Repository schreiben.

### 3. Adresse in der Mobilithek hinterlegen

Nur **dynamische** Abos auf Push umstellen. Statische Abos (Stammdaten,
Änderung höchstens täglich) bleiben bei Pull; beide Abos eines Anbieters sind
in der Mobilithek unabhängig voneinander.

Reihenfolge, damit keine Lücke entsteht (erprobt am 09.12.2026 mit Tesla):

1. Im Portal das dynamische Abo auf Push umstellen (Adresse siehe unten),
   „Verbindung testen“, speichern. Der Collector holt das Abo währenddessen
   weiter per Pull.
2. Warten, bis Push-Pakete ankommen (Herzschlag, siehe Abschnitt 4). Der
   Empfänger speichert sie auch, solange das Abo in `subscriptions.json` noch
   auf `pull` steht; die `<subscription_id>` in der URL reicht für die Zuordnung.
3. Erst dann in `~/docker/afir/secrets/subscriptions.json` das Abo mit
   `"mode": "push"` markieren und **nur den Collector** neu erstellen
   (`restart` liest die Dateien nicht neu ein):

   ```bash
   docker compose --env-file ~/docker/afir/secrets/.env up -d --no-deps --force-recreate afir-collector
   ```

   Im Log muss `push_skipped=<n>` stehen. Den Empfänger dabei **nicht** neu
   starten (siehe Abschnitt 5, „Push bricht ab“).

Pull und Push speichern in dieser Übergangszeit dieselben Pakete doppelt.
`build_events` überspringt Pakete mit bereits gesehenem Inhalt (Hash) und
schreibt nur echte Statuswechsel; beim Plausibilisieren (#92) trotzdem prüfen.

„Verbindung testen“ schickt ein Testpaket mit `testRequest`-Feldern. Der
Empfänger quittiert es, speichert und zählt es aber nicht (#150/#151). Der Test
setzt eine pausierte Zustellung **nicht** fort (beobachtet am 10.12.2026), dafür
die Checkliste in Abschnitt 4.6 verwenden.

Im Mobilithek-Portal beim Push-Abo als Zieladresse eintragen:

```text
https://<host>.<tailnet>.ts.net/push/<AFIR_PUSH_TOKEN>/<subscription_id>
```

Die `<subscription_id>` am Ende des Pfads ordnet jedes Paket eindeutig dem
passenden `offer_id` aus `subscriptions.json` zu. Alternativ funktioniert auch
`https://<host>.<tailnet>.ts.net/push/<AFIR_PUSH_TOKEN>` (Zuordnung dann über
`tableReference` bzw. `publicationCreator.nationalIdentifier`, unbekannte
Angebote landen verlustfrei unter `offer_id=unknown`).

### 4. Eingang und Herzschlag prüfen

Prüfen, ob Rohpakete im Datenverzeichnis ankommen (`ls -lt` listet die zuletzt
geänderten Stundendateien auf, `head` zeigt nur die ersten Zeilen):

```bash
ls -lt /srv/afir/raw/afir/dyn/offer_id=*/date=*/*.jsonl.gz | head
```

Prüfen, ob jede Minute ein Herzschlag (`"source": "receiver"`, `"alive": true`)
im Abrufprotokoll landet (`ls -t ... | head -n 1` wählt die neueste
Stundendatei, `tail -n 5` gibt deren letzte 5 Zeilen aus):

```bash
tail -n 5 "$(ls -t /srv/afir/raw/afir/fetchlog/date=*/*.jsonl | head -n 1)"
```

Ein `"alive": true` heißt nur, dass der Empfänger läuft, nicht dass Pakete
kommen. Ob die Push-Abos liefern, zeigt `/status` (ohne Token, nur auf dem
Host erreichbar):

```bash
curl -s http://127.0.0.1:8080/status | python3 -m json.tool
```

Je Push-Abo stehen dort `operator`, `offer_id`, `last_package_utc` (Zeitpunkt des
letzten gespeicherten Pakets, Testanfragen zählen nicht) und `stalled`.

**Stillstands-Wächter (#153):** Kommt für ein Push-Abo länger als
`AFIR_PUSH_STALL_MINUTES` (Standard 15) kein Paket, schreibt der Empfänger
**einmal** eine `WARNING`-Zeile `Push stall: <Betreiber> (offer_id=…)` ins Log,
alle `AFIR_PUSH_STALL_REMIND_HOURS` (Standard 6, `0` = aus) eine Erinnerung und
eine `INFO`-Zeile `Push recovered`, sobald wieder Pakete kommen. Nach dem Start
läuft die Frist ab Startzeit, weil ein Neustart der typische Auslöser ist.
`/health` bleibt dabei `ok`, damit der Healthcheck den Empfänger nicht neu
startet und die Pause verschlimmert.

```bash
docker compose --env-file ~/docker/afir/secrets/.env logs afir-receiver | grep -E 'Push (stall|recovered)'
```

Optional meldet der Empfänger Beginn und Ende eines Stillstands per Telegram,
wenn `AFIR_ALERT_TELEGRAM_BOT_TOKEN` und `AFIR_ALERT_TELEGRAM_CHAT_ID` in der
`.env` gesetzt sind (ohne beide Variablen keine Netzwerkzugriffe). Sendefehler
landen nur im Log. Die Variablen wirken erst nach einem Neustart des Empfängers;
danach die Push-Abos wieder anstoßen (Abschnitt 4.6).

### 5. Häufige Fehler beim Push-Empfänger

- **Container startet immer neu (Exit-Code 2):** `AFIR_PUSH_TOKEN` fehlt in der
  `.env`-Datei oder `subscriptions.json` ist ungültig (`docker compose --env-file ~/docker/afir/secrets/.env logs afir-receiver`
  zeigt die Ursache).
- **Mobilithek meldet HTTP 404:** Pfad oder `AFIR_PUSH_TOKEN` in der Portal-URL
  stimmt nicht mit der `.env`-Datei überein.
- **Mobilithek meldet HTTP 413:** Paket überschreitet das Größenlimit von 50 MB
  (roh oder entpackt).
- **Mobilithek meldet HTTP 500:** Schreibfehler im Datenverzeichnis (meist Platte
  voll — mit `df -h` prüfen). Die Mobilithek wiederholt fehlgeschlagene
  Push-Pakete nicht; betroffene Pakete stehen als `ERROR`-Meldung im Log.
- **Push bricht ab, der Empfänger ist aber `healthy`:** Schlägt eine Zustellung
  fehl (z. B. weil der Empfänger gerade neu gestartet wird), **pausiert** die
  Mobilithek die Zustellung des Abos und nimmt sie nicht von selbst wieder auf.
  Im Portal das Abo einmal auf Pull und wieder auf Push stellen und jeweils
  speichern (Checkliste in Abschnitt 4.6). Was danach kommt, hängt von der
  Dauer der Pause ab:
  - **Kurze Pause** (Minuten): Die Zustellung läuft genau beim nächsten Paket
    weiter, ohne Verlust (09.12.2026, Tesla: letztes Paket vor der Pause mit
    Daten von 08:00:57, erstes danach 08:00:58).
  - **Lange Pause** (09.12. 17:52 bis 10.12. 09:30 MEZ, rund 15 h): Bei Tesla
    und Monta lieferte die Mobilithek nur Daten ab etwa dem Wiederanstoßen
    (Tesla ab 08:59, Monta ab 09:04 MEZ), der Rest ist **verloren**. EnBW
    bekam dagegen den ganzen Rückstand ab 09.12. 12:45 MEZ nachgeliefert.
    Erklärung, die zu beiden Fällen passt: **Ein neuer Snapshot leert den
    Puffer eines Abos** (Testbericht vom 30.11.2026). Nach dem Wiederanstoßen
    kommt also nur, was seit dem letzten Snapshot gepuffert ist. Tesla
    erreicht bei rund 1,8 Deltas/s die Grenze von 3.500 Deltas etwa alle
    30 min, deshalb gehen dort alle Daten bis auf etwa die letzte halbe Stunde
    verloren. EnBW schickt offenbar keine regelmäßigen Snapshots, deshalb
    bleibt dort alles im Puffer. Jede Pause deshalb so schnell wie möglich
    beenden.

  Bei einer langen Pause, die sich nicht gleich beheben lässt, das Abo
  vorsorglich wieder auf `"mode": "pull"` stellen und den Collector neu
  erstellen. Den Empfänger deshalb nur neu starten, wenn es nötig ist, und
  danach prüfen, ob Pakete kommen. Der Stillstands-Wächter (Abschnitt 4 oben)
  meldet diesen Fall nach `AFIR_PUSH_STALL_MINUTES` im Log, unter `/status`
  (`"stalled": true`) und, falls eingerichtet, per Telegram.
- **Nach dem Umstellen kommen alte Daten:** Die Mobilithek liefert zuerst den
  aufgelaufenen Puffer ab dem letzten Snapshot nach (Tesla am 09.12.2026: ca.
  1 h Rückstand, 3–5 Pakete/s, also rund das Doppelte der laufenden Rate),
  danach laufend.

### 6. Push-Abos nach einem Neustart wieder anstoßen

Nach **jedem** Neustart des Empfängers (Deploy mit Änderungen am Empfänger,
`docker compose restart`, Docker-Update, Reboot oder Stromausfall von `hal`)
diese Checkliste abarbeiten. Die Mobilithek pausiert die Push-Abos sonst
stillschweigend.

1. Läuft der Empfänger? `docker compose ps` zeigt `afir-receiver` als
   `Up … (healthy)`, und `/health` antwortet:

   ```bash
   curl -s http://127.0.0.1:8080/health
   ```

2. Ist der Funnel-Pfad noch gesetzt (`tailscale funnel status` listet `/push`)?
   Nach einem Reboot startet `tailscaled` die Freigabe mit `--bg` von selbst.
3. Im Mobilithek-Portal **je Push-Abo**: Abo öffnen, auf Pull stellen und
   speichern, dann wieder auf Push stellen und speichern. Die Push-URL bleibt
   gleich (`https://<host>.<tailnet>.ts.net/push/<AFIR_PUSH_TOKEN>/<subscription_id>`,
   Werte in `~/docker/afir/secrets/`). „Verbindung testen“ allein reicht nicht.
4. Nach 1–2 Minuten prüfen, dass wieder Pakete kommen: Im Herzschlag steht für
   jedes Push-Abo eine Zahl größer `0`, und `/status` zeigt
   `"stalled": false` mit aktuellem `last_package_utc` (Abschnitt 4).

   ```bash
   tail -n 2 "$(ls -t /srv/afir/raw/afir/fetchlog/date=*/*.jsonl | head -n 1)"
   ```

5. Abos, die nach 5 Minuten noch `0` zeigen, noch einmal Pull → Push speichern.

---

## 5. Tagesdienst (`afir-daily`)

Der Dienst `afir-daily` rechnet die Rohdaten jeden Morgen zu Tageswerten
zusammen. Er läuft dauerhaft und arbeitet beim Start und danach täglich um
03:30 Uhr (Europe/Berlin, auch bei Sommer- und Winterzeit) vier Schritte ab:

1. Alle Tage ab `state/last_built_day` + 1 bis gestern werden nacheinander mit
   `build_day` aufbereitet (Nachholfunktion nach Strom- oder Netzausfall). Der
   Dienst prüft den freien Speicher vor jedem Tag. [Speicher im Blick behalten](#6-speicher-im-blick-behalten)
2. Danach werden die beiden Serving-Dateien **einmal** nach R2 hochgeladen
   (auch wenn mehrere Tage nachgeholt wurden).
3. Dann lädt der Dienst die Tageswerte je Ladepunkt hoch
   (`afir/daily/date=YYYY-MM-DD/daily.parquet`, nur fehlende oder neu
   gebaute Tage) und den neuesten Stammdaten-Stand (`afir/afir_sites.parquet`).
   Beim ersten Lauf nach dem Deploy sind das alle vorhandenen Tage auf einmal.
4. Zuletzt wendet der Dienst die [Aufbewahrung](#aufbewahrung) auf Rohdaten
   und bei gesetztem `AFIR_EVENTS_RETENTION_DAYS` auf Ereignisse an.

### Starten

Image bauen und den Dienst im Hintergrund starten (`up -d --build` baut das
Image neu, falls sich der Code geändert hat, und startet nur `afir-daily`;
nach einem Neustart von `hal` läuft er von selbst wieder an):

```bash
docker compose --env-file ~/docker/afir/secrets/.env up -d --build afir-daily
```

Die Logs ansehen (`logs -f` zeigt neue Einträge live; mit `Strg+C` beendest du
nur die Anzeige):

```bash
docker compose --env-file ~/docker/afir/secrets/.env logs -f afir-daily
```

Nach einem Lauf steht am Ende `Daily run finished: built N day(s) [...]`. Der
Dienst liest das Datenverzeichnis, das Kreis-Shapefile und die
`AFIR_R2_*`-Variablen. Beim ersten Start ohne `state/last_built_day` bereitet
er den gestrigen Tag auf. Ältere Tage **vorher** von Hand nachrechnen (siehe
unten, `build_day --date ... --until ...`). Sobald die Marke auf gestern steht,
kann die Aufbewahrung im selben Durchgang auch unaufbereitete Rohdaten löschen,
die älter als `AFIR_RAW_RETENTION_DAYS` sind.

### Fehler und Wiederholung

- **Ein Tag schlägt fehl:** Das Log enthält `Build of YYYY-MM-DD failed` samt
  Fehlermeldung. Der Dienst überspringt den Tag nicht, sondern bricht das
  Nachholen ab und versucht es beim nächsten Termin um 03:30 Uhr erneut.
  `state/last_built_day` bleibt auf dem letzten fertigen Tag.
- **Der Upload schlägt fehl:** Das Log enthält `Serving upload failed`. Der
  Dienst läuft weiter und `state/last_built_day` ist unberührt; der Upload wird
  bei jedem Lauf erneut versucht. Zur Meldung `leer` kommt es, solange noch
  kein Tag aufbereitet wurde. Zu wenige Tage oder Kreise gegenüber dem alten
  R2-Objekt lösen ebenfalls einen Abbruch aus (Plausibilitätsprüfung, #94); das
  alte Objekt bleibt dann erhalten.
- **Der Upload der Tageswerte schlägt fehl:** Das Log enthält
  `Curated upload failed`. Der fehlgeschlagene und alle späteren Tage werden
  beim nächsten Lauf erneut versucht. `leer` oder weniger als 90 % der
  Ladepunkte des alten Objekts lösen einen Abbruch aus; das alte Objekt
  bleibt.
- **Ohne `AFIR_R2_BUCKET`:** Der Upload wird übersprungen (Log-Hinweis, kein
  Fehler). Ist der Bucket gesetzt, aber eine andere `AFIR_R2_*`-Variable leer,
  steht deren Name im Log.
- **Ungültige Speichereinstellung.** Bei einem ungültigen `AFIR_MIN_FREE_GB`,
  `AFIR_DAILY_MIN_FREE_GB`, `AFIR_RAW_RETENTION_DAYS` oder
  `AFIR_EVENTS_RETENTION_DAYS` beendet sich der Tagesdienst sofort mit
  Exit-Code 2 und einer Fehlermeldung im Log.
- **`Cannot read .../state/last_built_day`:** Die Marke ist beschädigt. Der Dienst
  rechnet dann nichts, damit keine Lücke unbemerkt bleibt. Den Inhalt prüfen
  (`cat /srv/afir/state/last_built_day`, erwartet wird ein Datum wie
  `2026-12-01`) und die Datei korrigieren.

### Qualitätsbericht ansehen

Die Startwarnung zur Kreiszuordnung steht im Dienst-Log.
[Kreis-Shapefile für den Tagesdienst](#kreis-shapefile-für-den-tagesdienst)

Nach jedem aufbereiteten Tag schreibt der Dienst eine Zeile je dynamischem
Angebot nach `curated/afir_quality/` (bleibt auf `hal`, geht nicht nach R2).
Die fünf Angebote mit der schlechtesten Abdeckung stehen als Zeile
`Worst AFIR coverage on <Tag>: ...` im Log (`grep` filtert nur diese Zeilen):

```bash
docker compose --env-file ~/docker/afir/secrets/.env logs afir-daily | grep 'Worst AFIR coverage'
```

Den vollständigen Bericht eines Tages als Tabelle ausgeben (`run --rm` startet
einen einmaligen Container; pandas liest die Parquet-Datei und gibt alle
Spalten aus, die Spalten sind in der README unter „Qualitätsbericht“
erklärt):

```bash
docker compose --env-file ~/docker/afir/secrets/.env run --rm afir-daily \
  python -c "import pandas as pd; print(pd.read_parquet('/data/curated/afir_quality/date=2026-12-01/quality.parquet').to_string())"
```

### Sofort nachrechnen oder hochladen

Einen Zeitraum von Hand aufbereiten (`run --rm` startet einen einmaligen
Container mit denselben Einstellungen wie `afir-daily`; `--date` ist der erste,
`--until` der letzte Tag):

```bash
docker compose --env-file ~/docker/afir/secrets/.env run --rm afir-daily \
  python -m etl.afir.build_day --date 2026-11-28 --until 2026-12-01
```

Den Upload ohne Aufbereitung prüfen (`--dry-run` liest R2 und prüft alles,
lädt aber nichts hoch):

```bash
docker compose --env-file ~/docker/afir/secrets/.env run --rm afir-daily \
  python -m etl.afir.publish --dry-run
```

Den Dienst bei Bedarf anhalten (`stop` wartet höchstens 30 Sekunden; ein
abgebrochener Tageslauf ist unkritisch, weil `state/last_built_day` erst nach
allen Ausgaben fortgeschrieben wird und der Tag beim nächsten Lauf neu entsteht):

```bash
docker compose --env-file ~/docker/afir/secrets/.env stop afir-daily
```

---

## 6. Speicher im Blick behalten

Die Rohdaten wachsen laufend (besonders bei dynamischen Angeboten). Den
Speicherplatz deshalb regelmäßig prüfen.

Fällt der freie Platz unter `AFIR_MIN_FREE_GB` (Standard 10 GiB), schreibt der
Collector keine Rohdaten mehr und lässt die Zeiger unverändert. In jedem
Durchgang erscheint dann eine `WARNING` im Log und das Abrufprotokoll bekommt
`final_outcome = "error"`. Sobald wieder Platz frei ist, läuft der Abruf von
selbst weiter; in der Zwischenzeit verfallene Pakete lassen sich nicht
nachholen.

Der Tagesdienst prüft vor jedem Tag eine eigene, niedrigere Grenze auf
`AFIR_DATA_DIR`: `AFIR_DAILY_MIN_FREE_GB` (Standard 5 GiB). Die Aufbewahrung
löscht nur Rohdaten bereits aufbereiteter Tage. Stünden beide Dienste bei
derselben Grenze still, würde nichts mehr aufbereitet und nichts mehr
gelöscht, und der Collector bliebe dauerhaft stehen. Deshalb muss
`AFIR_DAILY_MIN_FREE_GB` kleiner als `AFIR_MIN_FREE_GB` sein; sonst steht beim
Start eine `WARNING` im Log.

Bei zu wenig Platz (`Low disk space ... below AFIR_DAILY_MIN_FREE_GB`) oder
einer fehlgeschlagenen Messung (`Disk space check failed`) nennt die Warnung
den aufgeschobenen Tag. Der Dienst lädt anschließend die vorhandenen
Serving-Dateien hoch und wendet die Aufbewahrung an. `state/last_built_day`
schützt die Rohdaten aufgeschobener Tage für das nächste Nachholen.

### Aufbewahrung

`AFIR_RAW_RETENTION_DAYS` (Standard `14`, auf microSD `7`) begrenzt die
Aufbewahrung für bereits aufbereitete Rohdaten. Bei leerem
`AFIR_EVENTS_RETENTION_DAYS` behält der Tagesdienst alle Ereignisse. Eine positive
ganze Zahl aktiviert die Löschung von Berliner Tagen, die strikt älter sind
als die Frist und bereits eine `curated/afir_daily/date=YYYY-MM-DD/daily.parquet`
haben. Die Ereignisse liegen unter `curated/afir_events/date=*` oder als
einzelne Tagesdateien unter `curated/afir_events/year=*/month=*/`. Der Dienst
führt die vollständige Historie in `curated/afir_daily/` und `serving/` fort.

Der Probelauf zeigt an, welche Rohdaten die Aufbewahrung löschen würde.

```bash
docker compose --env-file ~/docker/afir/secrets/.env run --rm afir-daily \
  python -m etl.afir.retention --dry-run
```

### Speicherverbrauch

Freien Platz auf der SD-Karte bzw. Festplatte anzeigen (`df -h` listet alle
Laufwerke und deren Auslastung in lesbaren Einheiten wie GB auf):

```bash
df -h
```

Speicherverbrauch der Rohpakete anzeigen (`du -sh` summiert den gesamten Ordner
`/srv/afir/raw` zu einer einzigen Zahl):

```bash
du -sh /srv/afir/raw
```

Bei Bedarf alle Unterordner im Datenverzeichnis einzeln vergleichen (`du -sh`
mit `*` zeigt die Größe von `raw`, `state` usw. getrennt an):

```bash
du -sh /srv/afir/*
```

---

## 7. Häufige Fehler (Pull-Collector)

Im Container-Log siehst du die Durchgangs-Zähler (`errors=...`,
`unavailable=...`), 404-Pausen und Konfigurationsfehler (`logs --tail 100`
zeigt die letzten 100 Logzeilen):

```bash
docker compose --env-file ~/docker/afir/secrets/.env logs --tail 100 afir-collector
```

Den genauen HTTP-Status (`http_status`) und die Fehlermeldung (`error`) je Abo
schreibt der Collector ins Abrufprotokoll (`ls -t ... | head -n 1` wählt die
neueste Stundendatei, `tail -n 5` zeigt deren letzte 5 Durchgänge):

```bash
tail -n 5 "$(ls -t /srv/afir/raw/afir/fetchlog/date=*/*.jsonl | head -n 1)"
```

- **HTTP 200 mit HTML (`unexpected content type 'text/html...'`):** Falscher
  Pfad in `AFIR_BASE_URL` (z. B. großes `V1.0` statt `v1.0` — die Mobilithek
  antwortet dann mit der HTML-Startseite statt DATEX II). Richtiger Wert in
  `.env`: `https://mobilithek.info:8443/mobilithek/api/v1.0/subscription/datexv3`.
- **HTTP 400 (`unexpected HTTP status 400`):** Die Abo-ID ist nicht numerisch
  (oder das Client-Zertifikat wurde nicht mitgesendet). In
  `~/docker/afir/secrets/subscriptions.json` prüfen, ob jede `subscription_id`
  ausschließlich aus Ziffern besteht.
- **HTTP 403 (`unexpected HTTP status 403`):** Das Zertifikat passt nicht zum
  Maschinenkonto oder das Abo ist nicht für dieses Maschinenkonto freigegeben.
  Im Mobilithek-Portal die Zuordnung von Abo und Maschinenkonto sowie die
  Dateien `client.crt.pem` und `client.key.pem` prüfen.
- **HTTP 406 (`unexpected HTTP status 406`):** Ein Pflicht-Header fehlt oder
  wird abgelehnt (die Mobilithek verlangt `Accept-Encoding: gzip`). Der
  Collector sendet den Header automatisch; tritt 406 dennoch auf, prüfen, ob ein
  Proxy Header verändert oder ob sich die Mobilithek-Schnittstelle geändert hat.
- **HTTP 404 (`subscription unknown or access limit exceeded`):** Entweder ist
  die Abo-ID unbekannt/beendet oder es gab zu viele Zugriffe — die Mobilithek
  unterscheidet beides nicht. Der Collector pausiert das Abo automatisch mit
  wachsendem Abstand (5, 10, 20, 40 bis höchstens 60 Minuten) und warnt nach
  24 Stunden durchgehend 404 deutlich im Log. Abo-ID im Portal prüfen.
- **TLS-Fehler (`SSLError` oder Zertifikatsfehler):** Meist ist die Systemuhrzeit
  auf `hal` verstellt oder das Zertifikat ist abgelaufen (oder `client.crt.pem`
  / `client.key.pem` fehlen bzw. sind nicht lesbar).
  - Uhrzeit und automatische Zeitsynchronisation prüfen (`timedatectl status`
    zeigt Datum, Uhrzeit und ob NTP aktiv ist):

    ```bash
    timedatectl status
    ```

  - Ablaufdatum des Zertifikats prüfen (`openssl x509` gibt das Enddatum aus):

    ```bash
    openssl x509 -in ~/docker/afir/secrets/client.crt.pem -noout -enddate
    ```

- **Container bricht sofort mit Exit-Code `2` ab:** Eine Variable in `.env` oder
  ein Eintrag in `subscriptions.json` ist ungültig. Die genaue Feldangabe steht
  im Log (`docker compose --env-file ~/docker/afir/secrets/.env logs afir-collector`).

---

## 8. Nach längerem Ausfall

Nach einem Strom-, Internet- oder Mobilithek-Ausfall musst du für den
Pull-Collector und den Tagesdienst **nichts tun**. Für Push-Abos gilt das
nicht: Nach einem Reboot von `hal` oder einem Neustart des Empfängers die
Checkliste in Abschnitt 4.6 abarbeiten, sonst bleiben sie pausiert.

- Der Collector prüft bei jedem Durchgang das Alter der gespeicherten Zeiger in
  `/srv/afir/state/cursor.json`. Ist ein Zeiger älter als
  `AFIR_CURSOR_MAX_AGE_MIN` (Standard: 60 Minuten), setzt der Collector ihn
  selbstständig zurück (`reset: true` im Abrufprotokoll) und beginnt automatisch
  beim nächsten Snapshot (#69).
- Durch `restart: unless-stopped` (Collector, Tagesdienst) bzw.
  `restart: always` (Push-Empfänger) starten die Container nach einem Neustart
  von `hal` wieder von selbst.
- Der Tagesdienst rechnet beim Start alle verpassten Tage nach und lädt danach
  die Serving-Dateien hoch (Abschnitt 5). Tage, an denen der Collector nicht
  lief, erscheinen mit entsprechenden Lücken (`unknown`) in den Daten.
- Nach einem Stromausfall ohne Netzzeit lohnt ein kurzer Blick auf
  `timedatectl status`, weil sowohl TLS als auch die Zeiger-Altersprüfung eine
  korrekte Systemuhrzeit brauchen.

### Neustarts von `hal`

Jeder Neustart von `hal` pausiert alle Push-Abos (Abschnitt 4.5). Bei Tesla
und Monta kostet das alle Daten bis zum Wiederanstoßen. Zwei Ursachen sind
bisher aufgetreten:

- **Geplante Neustarts durch Unattended-Upgrades.** Nach einem Update, das
  `/var/run/reboot-required` setzt (z. B. dbus, libc, Kernel), plant
  `unattended-upgrades` einen Neustart zur `Automatic-Reboot-Time`. Am
  11.12.2026 um 04:00 hat das alle Push-Abos für rund 13 h angehalten
  (Kommentar in #95). Ob und wann ein Neustart geplant ist, zeigen:

  ```bash
  grep -h "Shutdown msg" /var/log/unattended-upgrades/unattended-upgrades.log
  ls /var/run/reboot-required
  ```

  Empfehlung: In `/etc/apt/apt.conf.d/52unattended-upgrades-local`
  `Unattended-Upgrade::Automatic-Reboot "false";` setzen. Steht
  `/var/run/reboot-required`, von Hand zu einer Zeit neu starten, in der
  du direkt danach die Push-Abos wieder anstoßen kannst (Abschnitt 4.6).
  Einen bereits geplanten Neustart bricht `sudo shutdown -c` ab.
- **Ungeplante Neustarts.** Am 06., 07., 08. und 10.12.2026 startete `hal`
  ohne geplanten Neustart neu, meist im Zeitfenster des Tagesdienstes
  (ab 03:30, rund 1 h Last auf der microSD). Raspberry Pi OS schaltet einen
  Hardware-Watchdog mit 1 min Timeout ein
  (`/usr/lib/systemd/system.conf.d/40-rpi-enable-watchdog.conf`). Hängt das
  System länger, startet es ohne Logeintrag neu. Vermutung: Der Tagesdienst
  bringt die microSD unter Last zum Stocken. Das ist nicht belegt, weil das
  Journal von Raspberry Pi OS nur im RAM liegt
  (`/usr/lib/systemd/journald.conf.d/40-rpi-volatile-storage.conf`). Der
  SSD-Umzug (#62) dürfte die Ursache beheben.

Persistentes Journal einschalten (seit 11.12.2026 auf `hal`), damit der
nächste ungeplante Neustart nachvollziehbar ist. `--flush` schreibt das
laufende Journal sofort nach `/var/log/journal`:

```bash
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nStorage=persistent\nSystemMaxUse=500M\n' | sudo tee /etc/systemd/journald.conf.d/50-persistent.conf
sudo systemctl restart systemd-journald
sudo journalctl --flush
```

Prüfen, ob es greift (`File path` muss unter `/var/log/journal` liegen):

```bash
journalctl --header | grep -m1 "File path"
```

Nach einem unerwarteten Neustart zeigt `journalctl --list-boots` die Boots
und `journalctl -b -1 -e` das Ende des vorigen. Bei einem Watchdog-Reset
endet es ohne Herunterfahren mitten im Betrieb, bei Unterspannung stehen
dort meist `Undervoltage`-Meldungen. Den Stand der Spannung zeigt
`vcgencmd get_throttled` (`0x0` = keine Unterspannung seit dem Boot).

---

## 9. Sicherheit und Backups

### Nie ins Git-Repository committen

Diese Dateien gehören **ausschließlich** unter `~/docker/afir/secrets/` bzw.
`/srv/afir/` und niemals in das öffentliche Repository:

- Maschinenzertifikat und Schlüssel (`*.p12`, `*.pem`, `*.key`)
- Private `.env`-Datei (Zertifikatspasswort, `AFIR_PUSH_TOKEN`, R2-Schlüssel)
- Persönliche Abo-Liste (`subscriptions.json`)
- Rohpakete und Protokolle aus `/srv/afir/`

### Regelmäßiges Backup von `curated/` und `state/`

Die aufbereiteten Tagesdaten (`curated/`, vom Tagesdienst) und der Abrufzustand
(`state/` mit Zeigern und Endständen) sollten regelmäßig auf ein zweites Medium
oder einen anderen Rechner gesichert werden. `curated/` ist der einzige Ort der
Tageswerte je Ladepunkt; nach der Aufbewahrungsfrist gibt es die Rohdaten nicht
mehr. `serving/` lässt sich aus `curated/` neu berechnen.

Beide Ordner in ein komprimiertes Archiv mit Tagesdatum packen (`tar -czf`
erstellt eine `.tar.gz`-Sicherung im Home-Verzeichnis; vor dem ersten
aufbereiteten Tag fehlt `curated/`, dann nur `state` angeben):

```bash
tar -czf ~/afir-backup-$(date +%F).tar.gz -C /srv/afir state curated
```

So wird eine Sicherung zurückgespielt (Dienste vorher anhalten, damit nichts
in die Ordner schreibt; `tar -xzf` packt `state/` und `curated/` zurück nach
`/srv/afir` und überschreibt gleichnamige Dateien; das Datum im Dateinamen
anpassen; `afir-receiver` nur mitstarten, wenn `AFIR_PUSH_TOKEN` gesetzt ist,
sonst bricht er ab und startet wegen `restart: always` immer wieder neu):

```bash
docker compose --env-file ~/docker/afir/secrets/.env stop
tar -xzf ~/afir-backup-2026-12-01.tar.gz -C /srv/afir
docker compose --env-file ~/docker/afir/secrets/.env up -d afir-collector afir-daily
```

Danach in den Logs von `afir-daily` prüfen, dass der nächste Lauf ab
`state/last_built_day` + 1 fortsetzt. Die Rücksicherung gilt erst als geübt,
wenn sie einmal vollständig durchgespielt wurde (Epic #60).

Zusätzlich eine sichere Kopie von `~/docker/afir/secrets/` außerhalb von `hal`
aufbewahren, damit bei einem SD-Karten-Defekt Zertifikat, `.env` und
`subscriptions.json` sofort wiederherstellbar sind.
