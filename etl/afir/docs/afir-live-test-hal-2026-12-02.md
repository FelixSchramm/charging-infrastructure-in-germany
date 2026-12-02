# AFIR-Pull-Test auf hal am 2. Dezember 2026

Getestet wurde der Stand `9c7ab6a` von `origin/agents/afir` aus Epic #60 auf Linux 6.18.60 (aarch64). Unter den laufenden Containern, System- und Benutzerdiensten sowie Prozessen war vor dem ersten Abruf kein AFIR-Collector zu finden. Alle Abrufe liefen mit dem vorhandenen Maschinenzertifikat, `--once` und höchstens zwei Paketen pro Abo und Durchgang. Pilot und Gesamtmessung verwendeten jeweils eigene Rohdaten und Cursor.

## Linux und Portalexport

- `uv run --locked pytest -q etl/afir/tests` ergab 562 bestandene Tests in 53,93 Sekunden, einschließlich der 19 auf macOS fehlgeschlagenen Fälle beim atomaren Ersetzen von Parquet-Partitionen.
- `uv run --locked ruff check .` lief ohne Befund durch.
- Der Export enthielt 105 Abos. Die Einzelprüfung mit `load_subscriptions` bestätigte 92 aktive Pull-Abos, davon 47 statische und 45 dynamische. Die 13 beantragten Abos wurden vor dem Abruf ausgefiltert. Alle Zahlen entsprechen der Erwartung.

## Pilot mit Tesla Germany

Beide Durchgänge liefen um 04:33 Uhr MEZ. Der zweite Prozess verwendete den gespeicherten Zustand des ersten.

| Abo | Pakete im ersten Lauf | Endstatus | Pakete im zweiten Lauf | Endstatus |
|---|---:|---|---:|---|
| Statisch | 1 | HTTP 304 | 0 | HTTP 304 |
| Dynamisch | 2 | Paketlimit | 2 | Paketlimit |

Das statische Paket ergab 4.029 Ladepunkte und 12.953 Tarifzeilen. Aus dem dynamischen Snapshot und drei Deltas entstanden 4.032 Statuszeilen für 4.029 unterschiedliche Ladepunkte. Alle 4.029 Referenzen ließen sich einem statischen Ladepunkt mit EVSE-ID zuordnen.

Paketanzahlen und Bytezahlen im Fetchlog stimmten mit den gespeicherten Rohdaten überein. Nach dem zweiten Lauf entsprach jeder gespeicherte Cursor dem letzten Rohpaket seines Abos. Der statische ETag blieb gleich, der dynamische rückte vor. Alle vier dynamischen Paketinhalte waren unterschiedlich.

## Alle aktiven Pull-Abos

Der Gesamtdurchgang begann um 04:34:56 Uhr MEZ mit leeren Test-Cursorn. Die Pilotpakete sind in den folgenden Zahlen nicht enthalten. Die 92 abgerufenen Abos entsprechen 92 verschiedenen Angeboten.

| Ergebnis laut Fetchlog | Statisch | Dynamisch | Gesamt |
|---|---:|---:|---:|
| Ein Paket, anschließend HTTP 304 | 44 | 11 | 55 |
| Zwei Pakete, Ende am Testlimit | 0 | 31 | 31 |
| Kein Paket, HTTP 204 | 3 | 3 | 6 |
| HTTP- oder Verbindungsfehler | 0 | 0 | 0 |
| **Abos mit Daten** | **44 von 47** | **42 von 45** | **86 von 92** |
| **Gespeicherte Pakete** | **44** | **73** | **117** |

Die gespeicherten Pakete hatten zusammen 717.923.380 Byte entpackten Inhalt. Die sechs HTTP-204-Antworten entfielen auf **ParkLade** und **Evry Operations GmbH** (jeweils statisch und dynamisch), **Audi charging hub** (dynamisch) und **K.u.L. Rudnick Bau und Bauträger GmbH** (statisch). Alle übrigen aktiven Abos lieferten mindestens ein Paket. Der Befund gilt für diesen Abrufzeitpunkt.

Das dynamische Abo von **ELU Mobility** lieferte ein Paket und antwortete danach mit HTTP 304. **m8mit** (msu solutions GmbH) lieferte dynamisch zwei Pakete bis zum Testlimit. Push-Zustellung bleibt offen, da der Export ausschließlich Pull-Abos enthielt.
