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

## Inhalt der Rohpakete

Alle 117 Rohpakete stimmten in Anzahl und entpackter Bytezahl mit dem Fetchlog überein. Alle 86 Abos mit Daten lieferten mindestens eine Parserzeile. Die Parser erkannten in jedem Paket die zur Abo-Art passende DATEX-II-Struktur, ohne dass ein Paket an einem Parserfehler scheiterte.

| Ergebnis | Statisch | Dynamisch |
|---|---:|---:|
| Pakete | 44 | 73 |
| Ladepunkt- bzw. Statuszeilen vor Deduplizierung | 202.059 | 195.478 |
| Unterschiedliche Ladepunktreferenzen, je Angebot gezählt | 196.620 | 186.014 |

Von den 73 dynamischen Paketen erkannten die Parser 41 als Snapshot und 31 als Delta. Ein Paket von GP JOULE Connect lieferte 842 Statuszeilen mit unbekanntem Austauschprotokoll. Ein strukturell gültiges Paket von Eulektro enthielt keine Statuszeile. Das andere Paket desselben Abos lieferte Statusdaten.

| Dynamisches Angebot | Statuszeilen | Unterschiedliche dynamische Ladepunkte | Davon im statischen Partnerabo mit EVSE-ID gefunden |
|---|---:|---:|---:|
| elu-mobility | 1 | 1 | 1 von 1 (26 statische Ladepunkte) |
| m8mit | 358 | 357 | 351 von 357 (354 statische Ladepunkte) |

Bei den Tarifen meldete der statische Parser Nettopreise ohne Steuersatz für e-clearing.net. Für diese Preisbestandteile bleibt der Bruttopreis offen. Bei Monta, Ampeco und e-clearing.net übersprang er nicht unterstützte Preisarten.

## Tageswerte für den 2. Dezember

`build_day` hat den Berliner Kalendertag ausschließlich aus dem Gesamtdurchgang in 6 Minuten 34 Sekunden lokal verarbeitet. Als Stammdatenquelle dienten die statischen AFIR-Pakete und für die Kreiszuordnung das lokale VG250-Shapefile. Der optionale Abgleich mit dem BNetzA-Register in R2 war ausgeschaltet. Es erfolgte kein Upload.

| Lokale Ausgabe | Gemessener Umfang |
|---|---:|
| Statische Ladepunktzeilen | 202.059, davon 193.012 mit Kreiszuordnung |
| Ereignisse aus Snapshots / Deltas | 185.788 / 177 |
| Von der Pipeline erzeugte Lückenereignisse | 386.687 |
| Ladepunkt-Angebot-Tageszeilen | 197.003 aus 40 dynamischen Angeboten |
| Unterschiedliche EVSE-IDs in diesen Tageszeilen | 192.978 |
| Qualitätszeilen | 45, eine je dynamischem Angebot |
| Kreisaggregate | 1.200 Kombinationen aus Kreis und Leistungsklasse in 400 Kreisen |
| Betreiberaggregate | 358 |

**Kein Ladepunkt erreichte die Mindestabdeckung von 80 % für die Tagesauswertung.** Im Fetchlog des einmaligen Gesamtdurchgangs zählt nur die Startminute als beobachtet. Der Lauf begann um 04:34:56 Uhr MEZ. Sechs dynamische Pakete trafen noch in dieser Minute ein, die übrigen 67 in der nächsten. Nach Rundung auf ganze Minuten enthielt jede Tageszeile 1.440 unbekannte Minuten und 0 % Abdeckung. Bei sämtlichen Kreis- und Betreiberaggregaten blieben Tagesauslastung und Medianpreis leer.

116.049 Ladepunkt-Angebot-Zeilen enthielten einen zeitgewichteten kWh-Preis. Das belegt, dass die Pipeline Preisfelder aus den Paketen übernimmt. Der kurze Ausschnitt erlaubt keine belastbare Aussage zum typischen Tagespreis oder zur Tagesauslastung.

Von den 42 dynamischen Angeboten mit Daten erzeugten zwei keine Ladepunkt-Tageszeile. Bei **GLS Mobility** enthielt der Endstand 65 Ladepunkte ohne zugeordnete EVSE-ID. Fünf hatten keinen Stammdatentreffer, 60 Treffer hatten keine EVSE-ID. Bei **GP JOULE Connect** lieferte das Paket mit unbekanntem Austauschprotokoll 842 Parserzeilen und null Ereignisse. Für **elu-mobility** entstanden 26 Tageszeilen und für **m8mit** 354. Die Tagesverarbeitung berücksichtigt bei Lücken auch statisch bekannte Punkte, deshalb kann die Zeilenzahl die Anzahl tatsächlich empfangener dynamischer Punktreferenzen übersteigen.
