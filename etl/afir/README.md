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

Die Umgebungsvorlage enthält die Konfigurationsnamen. Für den Betrieb eine Kopie außerhalb des Repositories anlegen und dort die lokalen Pfade und Zugangsdaten setzen. Die Compose-Dienste und Startbefehle folgen mit Collector und Tagesdienst. [Umgebungsvorlage](deploy/.env.example)
