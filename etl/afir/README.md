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

Im aktuellen Grundgerüst (#66) prüft und protokolliert `main.py` lediglich die aufgelösten Einstellungen ohne Abos abzurufen; Abo-Konfiguration, HTTP-Client, Speicherlogik und Abrufschleife folgen in #67–#72.

## Container und Deploy (`deploy/`)

- `deploy/Dockerfile`: baut auf `python:3.13-slim` (ARM64-tauglich für Raspberry Pi 5 / `hal`), installiert die fixierten Laufzeitabhängigkeiten per `uv sync --frozen --no-dev` aus `pyproject.toml`/`uv.lock` und läuft als unprivilegierter Benutzer `afir` (UID 1000).
- `deploy/Dockerfile.dockerignore`: begrenzt den Build-Kontext auf `pyproject.toml`, `uv.lock` und den Python-Code unter `etl/` und schließt lokale `.env`-Dateien, Schlüssel und Tests aus.
- `deploy/docker-compose.yml`: definiert den Dienst `afir-collector` mit Bind-Mount `${AFIR_HOST_DATA_DIR}:/data`, schreibgeschütztem Secrets-Mount `${AFIR_HOST_SECRETS_DIR}:/secrets:ro`, `restart: unless-stopped`, CPU-/RAM-Limits (`1.0` CPU, `512M` RAM) zum Schutz parallel laufender Dienste wie Pi-hole sowie Log-Rotation (`json-file`, 5 × 10 MB). Der Tagesdienst `afir-daily` folgt in #88.
- `deploy/.env.example`: Vorlage aller Umgebungsvariablen (Host-Pfade, Container-Pfade, `AFIR_BASE_URL`, `AFIR_POLL_SECONDS`, `AFIR_MAX_PACKAGES_PER_DRAIN` und `AFIR_R2_*`).
