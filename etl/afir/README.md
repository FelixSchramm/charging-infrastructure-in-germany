# AFIR · Ladeinfrastruktur aus der Mobilithek

Die geplante Pipeline verbindet statische Angaben je Ladepunkt mit zeitlich geordneten Statusmeldungen. Die Arbeit an Collector und Tagesaggregation ist im [Epic #60](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/60) beschrieben.

| Bereich | Inhalt |
|---|---|
| `collector/` | Empfang von Snapshots und Deltas |
| `parser/` | Einlesen statischer und dynamischer DATEX-II-Pakete |
| `etl/afir/` | Tagesaggregation und Veröffentlichung der zusammengefassten Dashboard-Dateien |
| `deploy/` | Öffentliche Betriebsvorlagen für den Collector und den Tagesdienst |
| `tests/fixtures/` | Synthetische Beispiele für Offline-Tests |
| `docs/` | Feldkataloge und technische Messergebnisse |

Der Feldkatalog beschreibt IDs, Preise und Statuswerte an einem vollständigen Beispiel. Der frühere Testbericht dokumentiert mTLS, bedingte GET-Anfragen und anbieterspezifische Unterschiede. [EnBW-Feldkatalog](docs/afir-enbw-datenfelder-2026-12-01.md) · [Testbericht zur Mobilithek](docs/afir-testbericht-2026-11-30.md)

## Lokaler Betrieb

Die beiden Host-Verzeichnisse für Daten und Zugangsdaten liegen außerhalb des Git-Checkouts. Der Collector erhält Leserechte auf das Verzeichnis mit Maschinenzertifikat, Schlüssel und persönlicher Abo-Liste. Rohpakete, Tageswerte, Protokolle und Abrufzustand bleiben im privaten Datenverzeichnis. Für den späteren Dashboard-Upload sind die in #94 beschriebenen Aggregate vorgesehen.

Die Umgebungsvorlage enthält alle Konfigurationsnamen für Mobilithek und R2 (#94) ohne echte Werte. Für den Betrieb eine Kopie außerhalb des Repositories anlegen, dort die Pfade und Zugangsdaten setzen und Compose mit `--env-file <Pfad>` starten. [Umgebungsvorlage](deploy/.env.example)

## Collector (`collector/main.py`)

Der Einstiegspunkt des Pull-Collectors ist `python -m etl.afir.collector.main`. Unterstützte CLI-Optionen:

- `--once`: führt genau einen Durchgang aus und beendet den Prozess (für Tests und den ersten Live-Test).
- `--data-dir <Pfad>`: überschreibt das Zielverzeichnis für Rohdaten, Zustand und Protokolle (Fallback: Umgebungsvariable `AFIR_DATA_DIR`, Standard `/data`).

Im aktuellen Grundgerüst (#66) prüft und protokolliert `main.py` lediglich das aufgelöste Datenverzeichnis ohne Abos abzurufen. Eine ungültige Umgebungsvariable beendet den Start mit Exit-Code 2. Das Laden der Abo-Liste in die Abrufschleife, HTTP-Client und Speicherlogik folgen in #68–#72.

## Konfiguration und Abo-Liste (`collector/config.py`)

`config.py` liest alle `AFIR_*`-Umgebungsvariablen des Collectors an einer Stelle (`load_config`). Leere Variablen zählen als nicht gesetzt. Pfade werden hier nicht auf Existenz geprüft. Die Standardwerte entsprechen der [Umgebungsvorlage](deploy/.env.example); die R2-Variablen (`AFIR_R2_*`, #94) gehören dem Tagesdienst und werden hier nicht gelesen.

| Variable | Standard | Bedeutung |
|---|---|---|
| `AFIR_DATA_DIR` | `/data` | Rohdaten, Zustand, Protokolle (`--data-dir` hat Vorrang) |
| `AFIR_SUBSCRIPTIONS_FILE` | `/secrets/subscriptions.json` | persönliche Abo-Liste |
| `AFIR_CERT_FILE` / `AFIR_KEY_FILE` | `/secrets/client.crt.pem` / `/secrets/client.key.pem` | Maschinenzertifikat und Schlüssel für mTLS |
| `AFIR_BASE_URL` | `https://mobilithek.info:8443/mobilithek/api/v1.0/subscription/datexv3` | Endpunkt ohne Query-String |
| `AFIR_POLL_SECONDS` | `30` | Pause zwischen zwei Pull-Durchgängen (ganze Zahl ≥ 1) |
| `AFIR_MAX_PACKAGES_PER_DRAIN` | `500` | Paketlimit je Abo und Durchgang (ganze Zahl ≥ 1) |

Die echte Abo-Liste liegt nie im Repository (`subscriptions.json` steht in `.gitignore`), sondern auf dem Betriebsrechner. Vorlage mit drei fiktiven Einträgen: [`deploy/subscriptions.example.json`](deploy/subscriptions.example.json). `load_subscriptions(path)` erwartet ein JSON-Array von Objekten:

| Feld | Pflicht | Werte |
|---|---|---|
| `offer_id` | ja | nicht leerer Text |
| `subscription_id` | ja | nur Ziffern (Zahl oder Text), die API antwortet sonst mit 400; je Datei eindeutig |
| `kind` | ja | `dyn` (Status) oder `stat` (Stammdaten) |
| `operator` | ja | nicht leerer Text, frei wählbar |
| `mode` | nein | `pull` (Standard) oder `push`; `push` nur für `dyn`, der Abruf läuft dann über den Empfänger (#96) und die Abrufschleife überspringt das Abo |

Jeder Fehler (Datei nicht lesbar, kein gültiges JSON, kein Array, fehlendes oder unbekanntes Feld, unbekanntes `kind`/`mode`, `push` bei `stat`, nicht numerische oder doppelte `subscription_id`) löst `ConfigError` mit Position (`subscriptions[2]`) und Feldnamen aus. Der Wert der `subscription_id` steht bewusst nicht in der Meldung. Eine leere Liste ist gültig. Unbekannte Felder werden abgelehnt, damit ein Tippfehler wie `mdoe` nicht stillschweigend `pull` bedeutet.

## Abruf eines Pakets (`collector/client.py`)

`fetch_one(sub, cursor, config)` führt genau **einen** Request für ein Abo aus. Die Mobilithek liefert pro Request ein Paket aus ihrem Puffer; die Schleife, die alle neuen Pakete abholt, folgt in #72. `config` ist die `CollectorConfig` aus `config.py` (`base_url`, `cert_file`, `key_file`), die Abo-ID kommt aus `Subscription.subscription_id`.

Der Request ist `GET <AFIR_BASE_URL>?subscriptionID=<id>` mit Client-Zertifikat (mTLS, PEM) und 20 s Timeout. Der Standardendpunkt ist `.../v1.0/subscription/datexv3` (am 30.11.2026 getestet). Mit `.../api/V1.0/subscription?subscriptionID=` antwortet die Mobilithek mit der HTML-Startseite und Status 200, deshalb wird bei Status 200 auch der `Content-Type` geprüft.

| Header | Wert |
|---|---|
| `Accept-Encoding` | `gzip` (Pflicht, sonst 406); `requests` entpackt, der Body wird später neu komprimiert (#70) |
| `If-Modified-Since` | `cursor.last_modified`; ohne Zeiger (erster Abruf eines Abos) `Thu, 01 Jan 1970 00:00:00 GMT`, damit das älteste Paket im Puffer kommt, also der Snapshot |
| `If-None-Match` | `cursor.etag`, nur wenn vorhanden; der Code funktioniert mit und ohne ETag |

`Cursor(last_modified, etag=None)` beschreibt den Zeiger; Speicherung und Zurücksetzen folgen in #69.

Das Ergebnis ist ein `FetchResult` mit `outcome`:

| `outcome` | Bedingung | gefüllte Felder |
|---|---|---|
| `data` | Status 200, `Content-Type` `application/json`, `text/xml` oder `application/xml` (Parameter wie `;charset=UTF-8` sind erlaubt) und nicht leerer Body | `body` (Bytes), `last_modified`, `etag`, `content_type` (`last_modified`/`etag` sind `None`, wenn die API den Header nicht sendet) |
| `not_modified` | 304 | `http_status` |
| `empty` | 204 | `http_status` |
| `unavailable` | 404: Abo unbekannt **oder** Zugriffsgrenze überschritten, beides nicht unterscheidbar | `http_status`, `message` |
| `error` | alles andere: 200 mit anderem `Content-Type` (z. B. `text/html`) oder leerem Body, 400, 403, 406, 503, Timeout, Netzwerk- und Zertifikatsfehler | `message`, `http_status` (`None` ohne Antwort) |

`fetch_one` löst bei Netzwerkproblemen keine Ausnahme aus, sondern liefert `error`, damit die Abrufschleife ein Abo isolieren kann. Die `message` enthält nie die URL und damit nie die `subscription_id`: bei `requests`-Fehlern steht nur der Name der Ausnahme darin. Der Aufruf nutzt `requests.get` ohne Session, jeder Request baut die TLS-Verbindung neu auf.

## Container und Deploy (`deploy/`)

- `deploy/Dockerfile`: baut auf `python:3.13-slim` (ARM64-tauglich für Raspberry Pi 5 / `hal`), installiert die fixierten Laufzeitabhängigkeiten per `uv sync --frozen --no-dev` aus `pyproject.toml`/`uv.lock` und läuft als unprivilegierter Benutzer `afir` (UID 1000).
- `deploy/Dockerfile.dockerignore`: begrenzt den Build-Kontext auf `pyproject.toml`, `uv.lock` und den Python-Code unter `etl/` und schließt lokale `.env`-Dateien, Schlüssel und Tests aus.
- `deploy/docker-compose.yml`: definiert den Dienst `afir-collector` mit Bind-Mount `${AFIR_HOST_DATA_DIR}:/data`, schreibgeschütztem Secrets-Mount `${AFIR_HOST_SECRETS_DIR}:/secrets:ro`, `restart: unless-stopped`, CPU-/RAM-Limits (`1.0` CPU, `512M` RAM) zum Schutz parallel laufender Dienste wie Pi-hole sowie Log-Rotation (`json-file`, 5 × 10 MB). Der Tagesdienst `afir-daily` folgt in #88.
- `deploy/.env.example`: Vorlage aller Umgebungsvariablen (Host-Pfade, Container-Pfade, `AFIR_BASE_URL`, `AFIR_POLL_SECONDS`, `AFIR_MAX_PACKAGES_PER_DRAIN` und `AFIR_R2_*`).
