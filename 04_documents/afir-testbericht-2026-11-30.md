# AFIR-Anbindung: Testbericht und Bewertung des Epics #60

Stand: 30.11.2026. Grundlage: erste Tests mit dem Maschinenzertifikat auf hal,
das offizielle AFIR-Profil der Mobilithek (Version 01-00-00, Doku-Revision 2) und
die Technische Schnittstellenbeschreibung der Mobilithek (Version 1.3.2,
07.11.2025). Ergänzt den Plan `plans/2026-11-30_afir-anbindung.md`.

## Kurzfassung

- **Zugang funktioniert.** Zertifikat und Schlüssel sind gültig und passen
  zusammen, die Mobilithek akzeptiert das Zertifikat. Daten konnten noch nicht
  abgerufen werden, weil noch **keine Abos** bestehen.
- **Der Endpunkt im Epic ist falsch.** `.../api/V1.0/subscription?subscriptionID=`
  liefert die HTML-Startseite der Mobilithek mit Status 200. Ein Collector würde
  das als gültige Antwort speichern. Richtig ist
  `.../api/v1.0/subscription/datexv3?subscriptionID=`.
- **Der Abruf im Epic verliert Daten.** Die dynamischen Angebote sind
  Delta-Publikationen, und jeder Pull liefert genau ein Paket. Ein Abruf pro Minute
  und Abo reicht nicht, es muss je Abo bis „nichts Neues“ (304) gezogen werden.
- **Speicher:** Tägliche Aufbereitung auf hal und tägliches Hochladen kleiner
  Aggregate nach R2 ist machbar und passt locker in die 10 GB. Die Tageszeilen je
  Ladepunkt sollten auf hal bleiben, nicht in R2.
- **Gesamturteil Epic:** Architektur und Vorgehen (hal, Fixtures zuerst,
  Qualitätsbericht) sind gut. Abruf, Zustandslogik und Speicherziel müssen vor dem
  Start des Relays korrigiert werden; dazu unten eine Liste.

## 1. Testbericht

### 1.1 Zertifikat

| Prüfung | Ergebnis |
|---|---|
| Ablage | `~/docker/afir/secrets/` auf hal, Ordner `700`, Dateien `600`, nicht im Repo |
| Passwort | in `~/docker/afir/secrets/.env` (`MOBILITHEK_CERT_PASSWORD`) |
| Umwandlung p12 → PEM | erfolgreich, ohne `-legacy` |
| Inhaber | `CN=461c9dee.afir-ingest` |
| Aussteller | `CN=m2m_int_ca` (zwei CA-Zertifikate im p12, als `ca.pem` abgelegt) |
| Gültig | 30.11.2026 bis **29.11.2028** |
| Schlüssel passt zum Zertifikat | ja (Vergleich der öffentlichen Schlüssel) |

### 1.2 Endpunkte (mit Abo-ID `1`, die es nicht gibt)

| Aufruf | Status | Bedeutung |
|---|---|---|
| `api/v1.0/subscription/datexv3?subscriptionID=1` mit Zertifikat | 404, leerer Body | API antwortet; laut Doku „Abo nicht vorhanden“ |
| dasselbe ohne Zertifikat | 400 | mTLS wird erzwungen |
| dasselbe mit Zertifikat, ohne `Accept-Encoding: gzip` | 404 | ID wird vor dem Header geprüft; 406 erst mit echtem Abo testbar |
| `api/v1.0/subscription/datexv3?subscriptionID=abc` | 400, `application/problem+json` | ID muss numerisch sein |
| `api/v1.0/subscription/datexv3` ohne ID | 400, `application/problem+json` | wie dokumentiert |
| **`api/V1.0/subscription?subscriptionID=1`** (Epic, #68) | **200, `text/html`** | **keine API**, sondern die Startseite der Web-App |
| `api/v1.0/subscription?subscriptionID=1` | 404 | gleiche Antwort wie `datexv3` bei unbekannter ID, also **nicht** widerlegt; wird von einem anderen AFIR-Sammler (felixschirrmann/mobilithek) produktiv genutzt. Mit echtem Abo testen |
| `api/v1.0/subscription/1/clientPullService?subscriptionID=1` | 404 | ältere Form aus der Doku 1.2.2, offenbar nicht für DATEX II v3 |

Folge: Der Collector muss neben dem Statuscode auch den `Content-Type` prüfen
(nur `application/json` bzw. `text/xml` als Daten werten). Sonst kann ein falscher
Pfad oder eine Wartungsseite als gültiges Paket durchgehen.

### 1.2a Live-Test mit echten Abos (30.11.2026, ab 23:35 Uhr)

| Abo | Ergebnis |
|---|---|
| Evry dyn (`1064366031656161280`, Delta) | beide Endpunkte (`v1.0/subscription?` und `v1.0/subscription/datexv3?`) antworten; 5 min lang nur **204** (Puffer leer), auch mit `If-Modified-Since` 1970. Evry liefert derzeit nichts |
| Tesla stat (`1064368785372114944`, kein Delta) | **200**, `application/json`, 159 KB gzip / 2,4 MB entpackt, 0,9 s. 333 Standorte, 333 Stationen, **4.029 Ladepunkte** (fast alle 250 kW DC) |

Erkenntnisse:
- **Endpunkt:** Das Portal nennt je Abo `.../api/v1.0/subscription?subscriptionID=<id>`; dieser und `.../datexv3?` sind gleichwertig. Nur `V1.0` (groß) ist falsch.
- **ETag vorhanden**, mit Millisekunden (`"Mon, 30 Nov 2026 08:00:17.148 GMT"`). `If-None-Match` und `If-Modified-Since` liefern beide **304**. 304 zählt nicht als Datenbezug, 200 schon.
- **Tesla weicht vom Profil ab:** `modelBaseVersionG = "3.6"` (statt `"3"`), `profileVersionG = "01-00-00G"`. **Keine `externalIdentifier`**: die EVSE-ID steht direkt im `idG` des Ladepunkts (`DE*TSL*E0P16X9`). **Kein `stationIdBNetzA`.** Tarife stehen an der **Station** (`electricEnergy`), nicht am Ladepunkt: 333 Ad-hoc-Tarife, kWh-Preis 0,31–0,75 €, Median 0,51 €, teils **zeitabhängig** (`overallPeriod`/`validPeriod`, z. B. günstiger 00–04 Uhr).
- Folgen für die Parser (#75, #81): EVSE-ID aus `externalIdentifier`, sonst aus `idG`, wenn es wie eine EVSE-ID aussieht (`^[A-Z]{2}\*`); Tarife auf Ladepunkt- **und** Stationsebene suchen; zeitabhängige Preise auswerten; Profilversion nur protokollieren, nicht prüfen. Verknüpfung mit dem BNetzA-Register (#86) braucht einen Ersatzweg (Koordinaten/Adresse), wenn `stationIdBNetzA` fehlt.
- Echte Probe gesichert unter `~/docker/afir/data/samples/` auf hal (nicht im Repo).

### 1.3 Noch nicht getestet (braucht Abos)

- Format (JSON oder XML) und Größe der Pakete je Betreiber
- Liefert die API `ETag`, funktioniert `If-None-Match`? Die Startseite liefert
  einen `ETag`, das sagt über die API nichts aus.
- Anzahl Delta-Pakete pro Minute und Abo, Verhalten bis zum ersten 304
- Zugriffsgrenze (404 „maximale Anzahl an Zugriffen überschritten“)
- Wie oft ist `stationIdBNetzA` gefüllt, und trifft es IDs im Ladesäulenregister?
- Wie viele AFIR-Angebote es gibt. Die Suche im Portal braucht einen Login;
  die internen Schnittstellen der Website wurden bewusst nicht weiter abgefragt.

### 1.4 Erkenntnisse aus Profil und Schnittstellenbeschreibung

**Struktur.** Site → Station → Ladepunkt. Die dynamische Publikation verweist auf
Ladepunkte nur über deren interne UUID (`reference.idG`). EVSE-ID
(`externalIdentifier` mit `extendedValueG = "evseId"`) und
BNetzA-Ladestations-ID (`stationIdBNetzA`) stehen nur in der statischen
Publikation. Ohne aktuelle Stammdaten sind die dynamischen Daten nicht auswertbar.

**Delta-Logik.**
- Gesamtabbild (Snapshot) spätestens nach 3.500 Deltas oder 6 Stunden,
  dazwischen nur Änderungen, höchstens 1 Paket pro Sekunde.
- Die Mobilithek puffert die Pakete in Eingangsreihenfolge; ein neuer Snapshot
  leert den Puffer.
- Ein Pull ohne `If-Modified-Since` liefert das **neueste** Paket. Mit dem Header
  kommt das **nächste** Paket nach dem Zeitstempel. Initialisierung mit einem
  Zeitstempel weit in der Vergangenheit, das liefert den Snapshot.
- `Last-Modified` hat nur Sekundenauflösung. Laut Profil (Rev2) unterstützt die
  Mobilithek inzwischen auch ETag; die Schnittstellenbeschreibung 1.3.2 erwähnt
  das noch nicht.
- Pakete verfallen nach der Gültigkeitsdauer des Angebots. Längere Ausfälle von
  hal lassen sich nicht nachholen.

**Status.** Im Normalbetrieb nur `available`, `charging`, `reserved`;
`occupied` und `outOfStock` sollen nicht benutzt werden. Die Abbildung auf die vier
Klassen steht im Plan.

## 2. Speicherkonzept: täglich auf hal aufbereiten, Aggregate nach R2

### 2.1 Ausgangslage

| | |
|---|---|
| hal | Raspberry Pi 5, 4 Kerne, 8 GB RAM, **nur microSD** (119 GB, davon 82 GB frei), noch keine NVMe-SSD |
| R2 | 10 GB kostenlos; heute belegt: ca. 10 MB (Ladepunkte ~8 MB, KBA) |
| Datenmenge AFIR | 175.000 bis 200.000 Ladepunkte, Schätzung ca. 10 Statuswechsel pro Ladepunkt und Tag |

Weil die Echtzeitdaten als Deltas kommen, entfällt das Szenario „jede Minute der
vollständige Stand“ (15 bis 20 GB pro Tag) aus dem Epic. Relevant ist die Spalte
„nur Änderungen“ (ca. 0,2 GB pro Tag komprimiert, plus einige Snapshots pro Tag;
im Test messen).

### 2.2 Vorschlag

```
hal (dauerhaft)                                 R2 (einmal täglich)
raw/afir/        Deltas + Snapshots, gzip        -
                 Aufbewahrung 14-30 Tage
curated/afir_events/   Statuswechsel, dauerhaft  -
curated/afir_daily/    Zeile je Ladepunkt+Tag    -
curated/afir_sites/    Stammdaten-Snapshot       -
serving/ ────────────── täglich hochladen ──────▶ afir/afir_kreis_tag.parquet
                                                  afir/afir_betreiber_tag.parquet
                                                  afir/afir_stundenprofil.parquet
                                                  afir/afir_ladepunkt_monat.parquet (optional)
```

| Datensatz | Ort | Größe (Schätzung) | Begründung |
|---|---|---|---|
| Rohdaten | hal | ~0,2 GB/Tag, bei 30 Tagen ~6 GB | nur zum Nachrechnen, danach löschen |
| `afir_events` | hal | ~50 MB/Tag, ~18 GB/Jahr | Grundlage für alles Weitere, ins Backup |
| `afir_daily` je Ladepunkt | **hal** | ~5–10 MB/Tag, **~2–3,5 GB/Jahr** | in R2 wären die 10 GB nach 3 bis 4 Jahren voll; das Dashboard braucht sie nicht vollständig |
| Kreis × Tag | R2 | ~400 Zeilen/Tag, < 5 MB/Jahr | Hauptansicht im Dashboard |
| Betreiber × Tag | R2 | < 10 MB/Jahr | Vergleich der Betreiber, Datenqualität |
| Stundenprofil (Kreis × Wochentag × Stunde) | R2 | < 1 MB, wird überschrieben | typischer Tagesverlauf |
| Ladepunkt × Monat (optional) | R2 | ~200.000 Zeilen/Monat, ~50–80 MB/Jahr | Drill-down auf der Karte |

Ergebnis: Auf R2 kommen **unter 100 MB pro Jahr** dazu. Das passt auch mit der
Streamlit-Grenze von ~1 GB RAM: die App lädt nur die Serving-Dateien.

**Täglicher Ablauf auf hal** (z. B. 03:30 Uhr): Vortag aus Rohdaten aufbereiten
(DuckDB, out-of-core; mit 8 GB RAM unkritisch) → Serving-Dateien neu rechnen →
nach R2 hochladen mit der vorhandenen Prüfung aus `scripts/r2_storage.py`
(nicht leer, nicht deutlich kleiner als vorher) → Rohdaten älter als N Tage
löschen, aber nur wenn der Tag aufbereitet ist.

**Was dafür nötig ist:**
- Ein **R2-Token für hal** mit Schreibrecht auf den Bucket des Dashboards. Den
  GitHub-Token nicht wiederverwenden. Stand 30.11.2026: hal hat die R2-Zugangsdaten
  aus dem Swiss-Jobs-Projekt (`~/docker/afir/secrets/.env`); der Token funktioniert,
  erreicht aber nur den Bucket dieses Projekts (`data/`, `logs/`, `unterlagen/`),
  nicht den Bucket, aus dem das Dashboard liest.
- **NVMe-SSD vor dem Dauerbetrieb** (#62). Ein Testbetrieb von ein bis zwei Wochen
  auf der microSD ist vertretbar, wenn die Rohdaten gebündelt geschrieben werden
  (z. B. eine Datei pro Abo und Stunde statt einer pro Paket), weil viele kleine
  Schreibvorgänge die Karte verschleißen.
- **Backup** von `curated/` und dem Collector-Zustand (z. B. wöchentlich auf
  einen zweiten Datenträger). Das ist die einzige Kopie der Historie.

## 3. Bewertung des Epics #60

### 3.1 Was gut ist und bleiben sollte
- Abruf und Aufbereitung auf hal statt GitHub Actions: richtig, denn
  minütlicher Abruf ist in Actions nicht verlässlich möglich.
- Zielschema „eine Zeile je Ladepunkt und Tag“ mit `coverage_pct` und
  OBELIS-vergleichbarer Auslastung 06–22 Uhr.
- Offline-Entwicklung gegen Fixtures, Qualitätsbericht je Angebot, Nachholfunktion.
- Zertifikat nicht im Repo und nicht im Relay-Container.

### 3.2 Was falsch oder überholt ist

| # | Problem | Schwere | Betroffene Issues | Korrektur |
|---|---|---|---|---|
| 1 | Endpunkt `V1.0/subscription?subscriptionID=` liefert HTML mit 200 (**getestet**) | kritisch | #60, #68 | `v1.0/subscription/datexv3?subscriptionID=`; zusätzlich `Content-Type` prüfen |
| 2 | Ein Pull liefert ein Paket; ein Abruf pro Minute verliert Deltas | kritisch | #68, #72 | je Abo in einer Schleife bis 304 ziehen; Takt eher 10–30 s |
| 3 | Zustand über Paket- und Tagesgrenzen fehlt: bei Deltas ist der Status eines Ladepunkts nur bekannt, wenn der letzte Stand fortgeschrieben wird | kritisch | #77, #79, #82, #84 | Zustandstabelle „letzter Status je Ladepunkt“ pflegen; jeder Tag startet mit dem Endstand des Vortags; nach Lücke oder Neustart erst ab dem nächsten Snapshot zählen |
| 4 | Dynamische Pakete enthalten keine EVSE-ID, nur UUIDs | hoch | #74, #75, #77 | Zuordnung `idG → evse_id` aus den Stammdaten; Stammdaten täglich und bei Versionswechsel neu laden |
| 5 | Nur `If-Modified-Since` mit Sekundenauflösung | mittel | #69 | ETag bevorzugen, wenn die API ihn liefert; sonst `Last-Modified` und Duplikate über Paketinhalt erkennen |
| 6 | „Cloudflare wird für AFIR nicht genutzt“, Veröffentlichungsweg offen | mittel | #60, #64, #87 | täglicher Upload der Serving-Dateien nach R2 (Abschnitt 2); eigener R2-Token für hal |
| 7 | Mengengerüst „jede Minute vollständiger Stand, 15–20 GB/Tag“ | niedrig | #60, #83 | entfällt wegen Delta; Aufbewahrung nach Delta-Mengen auslegen |
| 8 | Verhalten bei 404 ist doppeldeutig (Abo ungültig oder Zugriffsgrenze) | mittel | #68, #72 | bei 404 Abo pausieren und mit wachsender Wartezeit erneut versuchen, im Abrufprotokoll markieren |
| 9 | Abo-Pflege skaliert nicht: jedes Angebot muss im Portal einzeln abonniert werden | mittel | #61, #67 | erst mit 3–5 großen Betreibern starten; später entscheiden, ob „alle“ realistisch ist |
| 10 | 30 Relay-Issues sind sehr kleinteilig (#69/#70/#71, #78/#79/#80) | niedrig | Relay | zusammenlegen spart Übergaben; kein Muss |

### 3.3 Empfohlene Reihenfolge
1. **Abos anlegen** (3–5 große Betreiber, `stat` + `dyn`) und den Live-Test aus dem
   Plan durchführen; offene Punkte aus 1.3 klären.
2. Issues #60, #68, #69, #72, #77, #79, #82, #87 nach Tabelle 3.2 anpassen;
   echte Pakete als Fixtures sichern (#63), dann erst den Relay starten.
3. Collector ein bis zwei Wochen auf der microSD laufen lassen und Mengen messen;
   parallel NVMe einbauen (#62).
4. Tagesjob mit R2-Upload, danach Dashboard-Tab „Nutzung“.

## Quellen
- Mobilithek AFIR-DATEX-II-Recharging-Profil (Version 01-00-00, Rev2, 10.04.2026):
  https://github.com/MobilithekDE/AFIR-DATEX-II-Recharging-Profil
- Mobilithek Technische Schnittstellenbeschreibung 1.3.2 (07.11.2025), Kapitel 4.3,
  4.4, 4.8, 7.2.3.2.1: https://mobilithek.info/cms/downloads/tssb-de
- ADR 0001: `04_documents/adr/0001-data-storage-and-query-layer.md`
