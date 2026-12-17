# AFIR · Ladeinfrastruktur aus der Mobilithek

Die Pipeline verbindet statische Angaben je Ladepunkt mit zeitlich geordneten Statusmeldungen und rechnet daraus eine Zeile je Ladepunkt und Berliner Kalendertag. Sie läuft auf `hal` (Raspberry Pi 5, Docker Compose); die Entstehung ist im [Epic #60](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/60) beschrieben. Der Code ist offline gegen synthetische Fixtures getestet; der Betrieb auf `hal` ist noch nicht live geprüft (#91, #92).

| Bereich | Inhalt |
|---|---|
| `collector/` | Pull-Abruf von Snapshots und Deltas |
| `receiver/` | HTTP-Push-Empfänger für dynamische Pakete (#96) |
| `parser/` | Einlesen statischer und dynamischer DATEX-II-Pakete |
| `etl/afir/*.py` | Tagesaufbereitung (`build_day.py`), Tagesdienst (`daily_runner.py`), Aufbewahrung der Rohdaten (`retention.py`), Upload der Dashboard-Dateien nach R2 (`publish.py`) |
| `deploy/` | Öffentliche Betriebsvorlagen für Collector, Empfänger und Tagesdienst |
| `tests/fixtures/` | Synthetische Beispiele für Offline-Tests |
| `docs/` | Feldkataloge und technische Messergebnisse |

Der Feldkatalog beschreibt IDs, Preise und Statuswerte an einem vollständigen Beispiel. Der frühere Testbericht dokumentiert mTLS, bedingte GET-Anfragen und anbieterspezifische Unterschiede. [EnBW-Feldkatalog](docs/afir-enbw-datenfelder-2026-12-01.md) · [Testbericht zur Mobilithek](docs/afir-testbericht-2026-11-30.md) · [Push-Entscheidung](docs/afir-push-entscheidung-2026-12-04.md)

## Lokaler Betrieb

Die beiden Host-Verzeichnisse für Daten und Zugangsdaten liegen außerhalb des Git-Checkouts. Der Collector erhält Leserechte auf das Verzeichnis mit Maschinenzertifikat, Schlüssel und persönlicher Abo-Liste. Rohpakete, Events, Protokolle, Qualitätsbericht und Abrufzustand bleiben im privaten Datenverzeichnis. Nach R2 (`afir/`) gehen täglich über den Tagesdienst die beiden Serving-Dateien (`serving/`, #94), die Tageswerte je Ladepunkt (`curated/afir_daily/`) und der neueste Stammdaten-Stand (`curated/afir_sites/`).

Die Umgebungsvorlage enthält alle Konfigurationsnamen für Mobilithek und R2 (#94) ohne echte Werte. Für den Betrieb eine Kopie außerhalb des Repositories anlegen, dort die Pfade und Zugangsdaten setzen und Compose mit `--env-file <Pfad>` starten. [Umgebungsvorlage](deploy/.env.example) · [Runbook für `hal`](deploy/RUNBOOK.md)

## Collector (`collector/main.py`)

Der Einstiegspunkt des Pull-Collectors ist `python -m etl.afir.collector.main`. Unterstützte CLI-Optionen:

- `--once`: führt genau einen Durchgang aus und beendet den Prozess (für Tests und den ersten Live-Test).
- `--data-dir <Pfad>`: überschreibt das Zielverzeichnis für Rohdaten, Zustand und Protokolle (Fallback: Umgebungsvariable `AFIR_DATA_DIR`, Standard `/data`).

Beim Start lädt `main()` die Konfiguration (`load_config`) und die Abo-Liste (`load_subscriptions`) und schreibt eine Logzeile `AFIR collector started (...)` mit Abo-Zahlen, `poll_seconds`, `max_packages_per_drain` und `request_timeout_seconds`. Eine ungültige Umgebungsvariable oder eine fehlende bzw. fehlerhafte Abo-Liste beendet den Start mit Exit-Code `2`.

Die Abrufschleife (`run_loop` / `drain_subscription`) setzt die Bausteine zusammen:

- **Taktung:** Durchgang alle `AFIR_POLL_SECONDS` (Standard 30 s), auf die Uhr ausgerichtet (`_seconds_until_next_tick`), sodass sich Abrufdauern nicht aufsummieren.
- **Auswahl je Durchgang:** Abos mit `mode: "push"` werden übersprungen (Empfänger #96). Dynamische Pull-Abos laufen in jedem Durchgang, statische beim Start und danach einmal pro Stunde.
- **Drain je Abo:** `load_cursor` (#69) → sequentiell `fetch_one` (#68) → bei `data` erst `append_raw` (#70) und danach `save_cursor` (#69), bis `not_modified`, `empty`, `unavailable`, `error` oder `AFIR_MAX_PACKAGES_PER_DRAIN` (`final_outcome = "limit"`) erreicht ist. Bei `not_modified` und `empty` bestätigt `touch_cursor` den Zeiger; bei `unavailable`/`error` bleibt der Zeiger unverändert. Liefert `save_cursor` `False` (weder ETag noch `Last-Modified`), bricht der Drain dieses Abos als `error` ab, statt dasselbe Paket bis zum Limit zu wiederholen.
- **Parallelität:** Bis zu 4 Abos gleichzeitig über `ThreadPoolExecutor` (`MAX_WORKERS = 4`), innerhalb eines Abos streng nacheinander. Zugriffe auf `cursor.json` werden über ein `threading.Lock` serialisiert, da `state.py` die Datei ohne Dateisperre liest und ersetzt.
- **404-Pause (`unavailable`):** Exponentielle Pause von 5, 10, 20, 40 bis höchstens 60 Minuten bei erhaltenem Zeiger. Nach 24 Stunden durchgehend 404 erscheint eine deutliche Ablauf-Warnung im Log; bei Erholung wird die Pause zurückgesetzt.
- **Fehlerisolation:** HTTP-Fehler, Ausnahmen beim Abruf oder beim Schreiben (z. B. ungültige `offer_id` oder `OSError`) betreffen nur das jeweilige Abo und brechen andere Abos nicht ab; bei fehlgeschlagenem `append_raw` wird der Zeiger nicht weitergesetzt. Python-Logzeilen enthalten nie die `subscription_id`.
- **Speicherplatz-Wächter (`AFIR_MIN_FREE_GB`):** Prüft vor jedem Durchgang (und im Drain vor jedem `append_raw`) per `shutil.disk_usage` den freien Platz auf dem Datenverzeichnis. Fällt der freie Platz unter `AFIR_MIN_FREE_GB` (Standard `10` GiB, `1024³` Bytes je GiB), erscheinen in jedem Durchgang eine deutliche `WARNING`-Meldung und Einträge mit `final_outcome = "error"` im Abrufprotokoll; Rohdaten werden nicht geschrieben und `cursor.json` bleibt vollständig unverändert (auch veraltete Zeiger werden nicht gelöscht), damit keine Pakete verloren gehen. Sobald wieder genug Platz frei ist, läuft der Abruf automatisch weiter.
- **Abschluss je Durchgang:** Schreibt eine Protokollzeile (`append_fetchlog`, #71 — auch bei 0 fälligen Abos) und eine Log-Zeile mit Zählern (`polled`, `skipped`, `packages`, `bytes`, `errors`, `unavailable`, `limit`, `resets`).
- **Sauberes Beenden (`SIGTERM`/`SIGINT`):** Der Signal-Handler setzt nur ein `threading.Event`. Laufende Pakete werden noch in Rohdaten und Zeiger abgeschlossen (`final_outcome = "limit"` bei abgebrochenem Drain), danach schreibt der Durchgang das Abrufprotokoll und beendet sich mit Exit-Code `0`.
- **Testbarkeit:** `fetch_fn`, `now` (Zeitquelle), `wait` und `stop_event` sind injizierbar, sodass Tests ohne Netzwerk und ohne Warten deterministisch laufen.

## Konfiguration und Abo-Liste (`collector/config.py`)

`config.py` liest alle `AFIR_*`-Umgebungsvariablen des Collectors an einer Stelle (`load_config`). Leere Variablen zählen als nicht gesetzt. Pfade werden hier nicht auf Existenz geprüft. Die Standardwerte entsprechen der [Umgebungsvorlage](deploy/.env.example); die R2-Variablen (`AFIR_R2_*`, #94) gehören dem Tagesdienst und werden hier nicht gelesen.

| Variable | Standard | Bedeutung |
|---|---|---|
| `AFIR_DATA_DIR` | `/data` | Rohdaten, Zustand, Protokolle (`--data-dir` hat Vorrang) |
| `AFIR_SUBSCRIPTIONS_FILE` | `/secrets/subscriptions.json` | persönliche Abo-Liste |
| `AFIR_CERT_FILE` / `AFIR_KEY_FILE` | `/secrets/client.crt.pem` / `/secrets/client.key.pem` | Maschinenzertifikat und Schlüssel für mTLS |
| `AFIR_BASE_URL` | `https://mobilithek.info:8443/mobilithek/api/v1.0/subscription/datexv3` | Endpunkt ohne Query-String |
| `AFIR_POLL_SECONDS` | `30` | Pause zwischen zwei Pull-Durchgängen (ganze Zahl ≥ 1) |
| `AFIR_MAX_PACKAGES_PER_DRAIN` | `40` | Paketlimit je Abo und Durchgang (ganze Zahl ≥ 1); hält einen Durchgang bei etwa 10 min ([Abstimmung](deploy/RUNBOOK.md#abruf-abstimmen-timeout-und-paketlimit)) |
| `AFIR_CURSOR_MAX_AGE_MIN` | `60` | ein gespeicherter Zeiger, dessen letzte Bestätigung länger her ist, wird zurückgesetzt (ganze Zahl ≥ 1, Minuten; [Zeiger](#zeiger-je-abo-collectorstatepy)) |
| `AFIR_MIN_FREE_GB` | `10` | Mindest-Freispeicher in GiB (`1024³` Bytes) für Rohdatenschreibvorgänge |
| `AFIR_REQUEST_TIMEOUT_SECONDS` | `60` | Timeout eines einzelnen Mobilithek-Requests in Sekunden (Zahl > 0, [Client](#abruf-eines-pakets-collectorclientpy)) |
| `AFIR_DAILY_MIN_FREE_GB` | `5` | Mindest-Freispeicher in GiB für die [Tagesaufbereitung](#tagesdienst-daily_runnerpy); muss kleiner als `AFIR_MIN_FREE_GB` sein |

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

Der Request ist `GET <AFIR_BASE_URL>?subscriptionID=<id>` mit Client-Zertifikat (mTLS, PEM) und `AFIR_REQUEST_TIMEOUT_SECONDS` Timeout (Standard 60 s). Mit den ursprünglichen 20 s endete im ersten Betrieb gut die Hälfte der dynamischen Drains mit einem Timeout, weil 2–4 % der Requests 20–33 s brauchen (#143). Seit dem längeren Timeout begrenzt erst `AFIR_MAX_PACKAGES_PER_DRAIN` die Drains der Dauer-Lieferanten; mit 500 dauerte ein Durchgang 79 min, deshalb ist der Standard 40. Der Standardendpunkt ist `.../v1.0/subscription/datexv3` (am 30.11.2026 getestet). Mit `.../api/V1.0/subscription?subscriptionID=` antwortet die Mobilithek mit der HTML-Startseite und Status 200, deshalb wird bei Status 200 auch der `Content-Type` geprüft.

| Header | Wert |
|---|---|
| `Accept-Encoding` | `gzip` (Pflicht, sonst 406); `requests` entpackt, der Body wird später neu komprimiert (#70) |
| `If-Modified-Since` | `cursor.last_modified`, nur wenn gesetzt; ohne Zeiger (erster Abruf eines Abos) `Thu, 01 Jan 1970 00:00:00 GMT`, damit das älteste Paket im Puffer kommt, also der Snapshot |
| `If-None-Match` | `cursor.etag`, nur wenn vorhanden; der Code funktioniert mit und ohne ETag |

`Cursor(last_modified=None, etag=None)` beschreibt den Zeiger. Der ETag ist der Hauptzeiger, `last_modified` der Ausweichweg für Anbieter ohne ETag; mindestens eines von beiden muss gesetzt sein (sonst `ValueError`). Ein Zeiger nur mit ETag sendet nur `If-None-Match`. Speicherung und Zurücksetzen stehen in `state.py` (unten).

Das Ergebnis ist ein `FetchResult` mit `outcome`:

| `outcome` | Bedingung | gefüllte Felder |
|---|---|---|
| `data` | Status 200, `Content-Type` `application/json`, `text/xml` oder `application/xml` (Parameter wie `;charset=UTF-8` sind erlaubt) und nicht leerer Body | `body` (Bytes), `last_modified`, `etag`, `content_type` (`last_modified`/`etag` sind `None`, wenn die API den Header nicht sendet) |
| `not_modified` | 304 | `http_status` |
| `empty` | 204 | `http_status` |
| `unavailable` | 404: Abo unbekannt **oder** Zugriffsgrenze überschritten, beides nicht unterscheidbar | `http_status`, `message` |
| `error` | alles andere: 200 mit anderem `Content-Type` (z. B. `text/html`) oder leerem Body, 400, 403, 406, 503, Timeout, Netzwerk- und Zertifikatsfehler | `message`, `http_status` (`None` ohne Antwort) |

`fetch_one` löst bei Netzwerkproblemen keine Ausnahme aus, sondern liefert `error`, damit die Abrufschleife ein Abo isolieren kann. Die `message` enthält nie die URL und damit nie die `subscription_id`: bei `requests`-Fehlern steht nur der Name der Ausnahme darin. Der Aufruf nutzt `requests.get` ohne Session, jeder Request baut die TLS-Verbindung neu auf.

## Zeiger je Abo (`collector/state.py`)

Damit jedes Paket genau einmal geladen wird, auch nach einem Neustart des Containers, speichert `state.py` den Zeiger (`Cursor`) je Abo in `<Datenverzeichnis>/state/cursor.json`. Die Datei ist ein JSON-Objekt, der Schlüssel ist die `subscription_id`:

```json
{"101": {"last_modified": "Mon, 30 Nov 2026 08:00:17 GMT", "etag": "\"Mon, 30 Nov 2026 08:00:17.148 GMT\"", "updated_at": "2026-12-01T08:00:00+00:00"}}
```

`etag` und `last_modified` sind `null`, wenn die API den Header nicht sendet (mindestens einer ist gesetzt). `updated_at` ist die UTC-Zeit des Abrufs, der den Zeiger zuletzt bestätigt hat.

| Funktion | Zweck |
|---|---|
| `load_cursor(sub, config, now=None)` | liefert `CursorLookup(cursor, reset)`. Ist `updated_at` älter als `AFIR_CURSOR_MAX_AGE_MIN`, wird der Eintrag gelöscht und `reset=True` gemeldet: gepufferte Pakete können verfallen sein, der nächste Abruf beginnt beim Snapshot. Der Aufrufer vermerkt das als `reset` im Abrufprotokoll (#71) |
| `save_cursor(sub, result, config, now=None)` | speichert den Zeiger eines `data`-Ergebnisses; jedes andere Ergebnis löst `ValueError` aus. Liefert die API weder ETag noch `Last-Modified`, bleibt der alte Zeiger, es gibt eine Warnung und `False` |
| `touch_cursor(sub, config, now=None)` | setzt nur `updated_at` neu, nach `not_modified` oder `empty`. Sonst würde ein ruhiges Abo nach 60 Minuten zurückgesetzt, obwohl der letzte Abruf bestätigt hat, dass nichts Neueres existiert. Nicht für `error`/`unavailable` aufrufen |

**Reihenfolge für die Abrufschleife (#72):** `save_cursor` erst aufrufen, **nachdem** das Paket in den Rohdaten liegt (#70). Bei einem Absturz dazwischen wird das Paket erneut geladen statt verloren.

Das Schreiben ist atomar: temporäre Datei im selben Verzeichnis, `fsync`, dann `os.replace`; ein Stromausfall hinterlässt die alte oder die neue Datei, nie eine halbe. Fehlt die Datei, ist der Stand leer. Eine kaputte Datei (kein JSON, kein Objekt) ergibt ebenfalls einen leeren Stand plus Warnung, einzelne ungültige Einträge werden verworfen (Warnung mit Anzahl); die betroffenen Abos beginnen dann beim Snapshot. Meldungen enthalten nie die `subscription_id`. Schreibfehler (`OSError`) werden nicht verschluckt, damit ein Zeiger nie stillschweigend verloren geht.

## Rohpakete (`collector/raw.py`)

Die Rohdaten sind die Quelle für jede spätere Neuberechnung, deshalb wird jedes `data`-Paket unverändert gespeichert. Weil Delta-Angebote bis zu ein Paket pro Sekunde liefern, gibt es **keine Datei pro Paket** (bis zu 86.400 Dateien pro Tag und Angebot, schlecht für die microSD), sondern eine Datei pro Angebot und Stunde:

```text
<Datenverzeichnis>/raw/afir/<kind>/offer_id=<offer_id>/date=<YYYY-MM-DD>/<HH>Z.jsonl.gz
```

`<kind>` ist `dyn` oder `stat`, Datum und Stunde sind die Abrufzeit in **UTC** (auch wenn `fetched_at` mit anderem Offset übergeben wird). Jede Zeile der Datei ist ein JSON-Objekt:

| Feld | Inhalt |
|---|---|
| `fetched_at` | Abruf- bzw. Eingangszeit, UTC, auf Millisekunden (`2026-12-01T08:15:30.250+00:00`) |
| `subscription_id` | Abo-ID als Text |
| `last_modified`, `etag`, `content_type` | Antwort- bzw. Anfrage-Header, `null` wenn nicht gesendet |
| `body` | unveränderter Paketinhalt als Text (JSON oder XML) |
| `source`, `received_at`, `seq` | nur bei Push (#96): `"push"`, Eingangszeit in UTC mit Nanosekunden (`...123456789+00:00`) und laufende Nummer je Prozess |

| Funktion | Zweck |
|---|---|
| `append_raw(data_dir, sub, result, fetched_at)` | hängt das Paket an die Stundendatei an und liefert `RawWrite(path, bytes_written)`; `bytes_written` ist die Größe des angehängten gzip-Members (komprimiert). Nur für Ergebnis `data` mit Body, sonst `ValueError`. `fetched_at` muss eine Zeitzone haben |
| `iter_raw(path)` | liefert die Zeilen einer Stundendatei als Dictionaries in Schreibreihenfolge. Eine abgeschnittene letzte Zeile (Stromausfall) wird mit Warnung übersprungen statt abzubrechen |

Jedes Paket wird als **eigenes gzip-Member** angehängt; eine gzip-Datei mit mehreren Membern liest jeder gzip-Leser als einen Strom (`gzip.decompress`, `zcat`). Die Zeile wird im Speicher komprimiert, mit einem einzigen `write` angehängt und danach mit `flush` und `os.fsync` auf den Datenträger geschrieben. Mehrere Pakete derselben Sekunde landen daher in Abrufreihenfolge in derselben Datei. `append_raw` wirft Schreibfehler (`OSError`) weiter: dann darf die Abrufschleife (#72) den Zeiger nicht speichern, das Paket wird erneut geladen.

`body` wird als UTF-8 gelesen, Bytes, die kein gültiges UTF-8 sind (etwa XML in ISO-8859-1), bleiben mit `surrogateescape` verlustfrei erhalten. Aus dem gelesenen `body` lassen sich die Originalbytes mit `body.encode("utf-8", "surrogateescape")` zurückholen.

`kind` und `offer_id` werden Verzeichnisnamen. `offer_id` ist freier Text aus der privaten Abo-Liste, deshalb erlaubt `append_raw` nur Buchstaben, Ziffern, `_`, `.` und `-` ohne führenden Punkt und wirft sonst `ValueError` (kein Ausbrechen aus dem Datenverzeichnis über `..` oder `/`).

**Grenzen nach einem Stromausfall:** Ein Ausfall mitten im `write` hinterlässt ein abgeschnittenes letztes Member. `iter_raw` gibt dann alle lesbaren Zeilen davor zurück und überspringt den Rest. Hängt der Collector danach in derselben Stunde weitere Pakete an, liegt das abgeschnittene Member mitten in der Datei: `iter_raw` hört an dieser Stelle mit einer Warnung auf und liefert die späteren Pakete derselben Stundendatei nicht. Die Bytes bleiben in der Datei; ein Leser, der am nächsten gzip-Kopf (`1f 8b`) neu aufsetzt, könnte sie zurückholen (nicht umgesetzt). Zeilen, die ein vollständiges Member bilden, aber kein JSON-Objekt sind, werden einzeln übersprungen.

**Reihenfolge für die Abrufschleife (#72):** erst `append_raw`, danach `save_cursor` (#69). Die inhaltsbasierte Duplikaterkennung für Anbieter ohne ETag (Hintergrund von #69) ist nicht Teil dieses Moduls.

## Abrufprotokoll (`collector/fetchlog.py`)

Die Aufbereitung muss einen Ausfall (Strom, Internet, Mobilithek) von „frei“ unterscheiden (Datenabdeckung) und Unterbrechungen der Delta-Kette erkennen. Dafür schreibt die Abrufschleife (#72) **eine Zeile je Durchgang** in eine Stundendatei:

```text
<Datenverzeichnis>/raw/afir/fetchlog/date=<YYYY-MM-DD>/<HH>Z.jsonl
```

Datum und Stunde sind der Beginn des Durchgangs (`run_at`) in **UTC**. Die Datei ist unkomprimiert, damit sie sich mit `tail` und `grep` lesen lässt (etwa 2 Zeilen pro Minute). Eine Zeile sieht so aus (hier umbrochen):

```json
{"run_at": "2026-12-01T08:15:30.250+00:00", "results": [
  {"offer_id": "offer-a", "subscription_id": "101", "kind": "dyn", "packages": 3,
   "final_outcome": "not_modified", "reset": false, "http_status": 304,
   "last_modified": "Mon, 30 Nov 2026 08:00:17 GMT", "bytes": 4210, "error": null}]}
```

| Feld je Abo | Inhalt |
|---|---|
| `offer_id`, `subscription_id`, `kind` | wie in der Abo-Liste (das Protokoll bleibt im privaten Datenverzeichnis) |
| `packages` | Anzahl der in diesem Durchgang gespeicherten `data`-Pakete |
| `final_outcome` | Ende des Abrufs: `not_modified` (304), `empty` (204), `unavailable` (404), `error` oder `limit` |
| `reset` | `true`, wenn vor diesem Durchgang ein veralteter Zeiger verworfen wurde (`reset` aus `load_cursor`, #69) |
| `http_status` | Status der letzten Anfrage, `null` ohne Antwort |
| `last_modified` | `Last-Modified` des zuletzt gespeicherten Pakets, `null` wenn keines gespeichert wurde |
| `bytes` | Summe der gespeicherten Paketgrößen (`len(result.body)`, unkomprimiert) |
| `error` | kurze Ursache bei `unavailable`/`error` (`FetchResult.message`, enthält nie die URL), sonst `null` |

`limit` heißt: `AFIR_MAX_PACKAGES_PER_DRAIN` wurde erreicht, bevor die API mit 304 antwortete. Im Puffer der Mobilithek liegen noch Pakete (Rückstand), der nächste Durchgang holt ab dem gespeicherten Zeiger weiter; `limit` ist kein Fehler. Mit dem Standardlimit 40 enden auf `hal` etwa 30 % der dynamischen Drains so, weil viele Betreiber laufend liefern ([Messung](deploy/RUNBOOK.md#abruf-abstimmen-timeout-und-paketlimit)). Zeiträume ohne Protokollzeile (Pi aus, Collector gestoppt) gelten in der Aufbereitung automatisch als Ausfall. Ein Durchgang ohne Abos schreibt trotzdem eine Zeile mit leerer `results`-Liste: der Collector lief, es gab nur nichts abzufragen.

| Funktion | Zweck |
|---|---|
| `FetchLogResult(offer_id, subscription_id, kind, final_outcome, packages=0, reset=False, http_status=None, last_modified=None, bytes=0, error=None)` | ein Eintrag von `results`; ein unbekanntes `final_outcome` löst `ValueError` aus |
| `append_fetchlog(data_dir, run_at, results)` | hängt die Zeile eines Durchgangs an die Stundendatei an und liefert deren Pfad. `run_at` muss eine Zeitzone haben (sonst `ValueError`) |
| `append_receiver_heartbeat(data_dir, run_at, packages)` | schreibt den minütlichen Herzschlag des Push-Empfängers (`source: "receiver"`, `alive: true`, `packages: {<offer_id>: <n>}`) in dieselbe Stundendatei |
| `iter_fetchlog(path)` | liefert die Zeilen einer Stundendatei als Dictionaries (Collector-Durchgänge und Empfänger-Herzschläge) in Schreibreihenfolge |

Die Zeile wird mit einem einzigen `write` angehängt, danach folgen `flush` und `os.fsync`. Schreibfehler (`OSError`) werden nicht verschluckt. Nach einem Stromausfall kann die letzte Zeile abgeschnitten sein: `iter_fetchlog` überspringt sie und jede Zeile, die kein JSON-Objekt ist, mit einer Warnung und liest danach weiter (anders als bei den gzip-Rohdaten hängt eine kaputte Zeile die folgenden nicht mit ab). Ohne Zeilenende wird der erste Durchgang nach dem Neustart an die abgeschnittene Zeile angehängt und geht mit ihr verloren; erst die Zeilen danach sind wieder lesbar. Beide Durchgänge zählen in der Aufbereitung als Ausfall, das ist die vorsichtige Lesart (der Stromausfall war ohnehin einer).

## Push-Empfänger (`receiver/app.py`)

Der Push-Empfänger ist der Standardweg für dynamische Abos mit vielen Deltas (z. B. Tesla mit ~1,8 Paketen/s); der Pull-Collector bleibt für statische Abos und als Ausweichweg. Einstiegspunkt: `python -m etl.afir.receiver.app` (Optionen `--data-dir`, `--host`, `--port`).

**Technikwahl (`http.server.ThreadingHTTPServer` statt `starlette`/`uvicorn`):** Der Dienst läuft hinter Tailscale Funnel (#95), ist auf dem Host nur über `127.0.0.1` erreichbar und bedient nur drei Endpunkte (`POST /push/...`, `GET /health` und `GET /status`). TLS übernimmt `tailscaled` auf dem Host; Funnel gibt nur den Pfad `/push` öffentlich frei. `ThreadingHTTPServer` aus der Python-Standardbibliothek vermeidet zusätzliche Laufzeitabhängigkeiten im Container-Image, verarbeitet parallele Push-Anfragen in Threads, begrenzt Körpergrößen und Socket-Timeouts direkt und beendet sich auf `SIGTERM`/`SIGINT` sauber.

| Variable | Standard | Bedeutung |
|---|---|---|
| `AFIR_PUSH_TOKEN` | *(Pflicht)* | geheimer Pfad-Token (z. B. `openssl rand -hex 24`); fehlt er, beendet sich der Start mit Exit-Code `2` |
| `AFIR_DATA_DIR` | `/data` | Rohdaten und Abrufprotokolle (`--data-dir` hat Vorrang) |
| `AFIR_SUBSCRIPTIONS_FILE` | `/secrets/subscriptions.json` | persönliche Abo-Liste aus #67 |
| `AFIR_RECEIVER_HOST` / `AFIR_RECEIVER_PORT` | `0.0.0.0` / `8080` | Bind-Adresse und Port im internen Docker-Netz |

**Endpunkte und Ablauf:**

- **`GET /health`:** antwortet mit HTTP `200` und `{"status":"ok"}` für den Tunnel und den Docker-Healthcheck.
- **`GET /status`:** JSON `{"push": [...]}` mit je Push-Abo `operator`, `offer_id`, `last_package_utc` (letztes gespeichertes Paket, `null` seit dem Start ohne Paket) und `stalled`. Enthält keinen Token; Funnel gibt nur `/push` frei, `/status` ist also nur auf dem Host erreichbar.
- **Stillstands-Wächter (`receiver/stall.py`, #153):** Nach einer Fehlzustellung pausiert die Mobilithek ein Push-Abo, der Empfänger bleibt aber `healthy`. Der Wächter merkt sich je `push`-Abo den Zeitpunkt des letzten gespeicherten Pakets (Testanfragen zählen nicht) und prüft nach jedem Herzschlag. Liegt er länger als `AFIR_PUSH_STALL_MINUTES` (Standard 15) zurück, schreibt er **einmal** `WARNING Push stall: <Betreiber> (offer_id=…)`, wiederholt sie alle `AFIR_PUSH_STALL_REMIND_HOURS` (Standard 6, `0` = aus) und schreibt `INFO Push recovered`, sobald wieder Pakete kommen. Nach dem Start läuft die Frist ab der ersten Prüfung direkt beim Start. Sind `AFIR_ALERT_TELEGRAM_BOT_TOKEN` und `AFIR_ALERT_TELEGRAM_CHAT_ID` gesetzt, geht Beginn und Ende eines Stillstands zusätzlich per Telegram raus (Timeout 10 s, Fehler nur im Log, Token nie im Log); ohne beide Variablen gibt es keine Netzwerkzugriffe. `/health` bleibt unverändert, damit der Healthcheck den Empfänger nicht neu startet.
- **`POST /push/<AFIR_PUSH_TOKEN>`** oder **`POST /push/<AFIR_PUSH_TOKEN>/<subscription_id>`:**
  - **Zugriffsschutz:** Da hinter dem Tunnel kein Client-Zertifikat der Mobilithek geprüft werden kann, schützt der geheime Token (zeitkonstanter Vergleich via `hmac.compare_digest`). Falscher oder fehlender Token liefert sofort `404`, **ohne den Request-Body zu lesen**. Weder Token noch `subscription_id` erscheinen je in Python-Logs; das Standard-Zugriffslog von `http.server` ist abgeschaltet.
  - **Größenlimit und Timeout:** Standardmäßig höchstens `50 MB` (`DEFAULT_MAX_BODY_BYTES`, sowohl roh als auch nach gzip-Entpackung gegen Zip-Bomben; Überschreitung → `413`), Socket-Timeout `30 s` (`408`), Unterstützung für `Content-Length` und `Transfer-Encoding: chunked`.
  - **Inhalt:** Gzip-komprimierte Bodies (`Content-Encoding: gzip` oder gzip-Magic-Bytes `1f 8b`) werden entpackt. Bei `Content-Type` `text/xml`/`application/xml` wird XML geprüft und als Text gespeichert; sonst wird JSON geprüft. Kaputtes JSON, kaputtes XML oder defektes gzip erzeugen eine Warnung im Log, werden aber **trotzdem unverändert gespeichert und quittiert** (Rohdaten sind die Wahrheit).
  - **Angebotszuordnung:** 1. `<subscription_id>` aus dem Pfad (empfohlen, eindeutig), 2. eindeutiger Treffer über `tableReference` (`idG`/`id`) auf `offer_id`, 3. eindeutiger Treffer über `publicationCreator.nationalIdentifier` auf `offer_id` oder `operator`, 4. Fallback `offer_id=unknown` (kein Paket wird verworfen).
  - **Speichern vor Quittung:** Schreibt über `append_raw` (#70) mit `source="push"`, `received_at` (UTC mit Nanosekunden) und laufender Nummer `seq` je Prozess. Eine Sperre je `offer_id` verhindert, dass parallele Push-Anfragen derselben Stunde gzip-Member in derselben Datei verschachteln. Die Aufbereitung (#77) verarbeitet je Angebot die Pakete in Rohdatenreihenfolge und verwendet die Empfangszeit, um sie relativ zu Kettenbrüchen einzuordnen. Schlägt das Schreiben fehl (z. B. Platte voll), loggt der Dienst laut (`ERROR`, Hinweis dass die Mobilithek nicht wiederholt) und antwortet mit `500`.
  - **Quittung:** Nach erfolgreichem Schreiben antwortet der Empfänger mit HTTP `200`, `Content-Type: text/xml`, `Content-Encoding: gzip` und einer gültigen DATEX-II-v3-`putSnapshotDataOutput`-XML (`returnStatus = ack`, `codedExchangeProtocol` aus dem empfangenen Paket mit Fallback `snapshotPush`, aktueller `messageGenerationTimestamp` in UTC).
  - **Testanfrage aus dem Portal (#150):** Ein Paket von „Verbindung testen“ (`payload[]._version` oder `commonGenericPublication.genericPublicationName` gleich `testRequest`, bei XML `genericPublicationName`) wird mit derselben Quittung beantwortet, damit der Test im Portal gelingt, aber weder gespeichert noch im Herzschlag gezählt. Der Dienst schreibt dazu eine INFO-Zeile ohne Token und Abo-ID. `parse_dynamic` überspringt solche Pakete ebenfalls (`package_info["test_request"] = True`, keine Zeilen), damit früher gespeicherte Testanfragen nicht in die Tagesaggregation gelangen.
- **Herzschlag:** Ein Hintergrund-Thread schreibt beim Start und danach jede volle Minute eine Zeile in `<Datenverzeichnis>/raw/afir/fetchlog/date=<YYYY-MM-DD>/<HH>Z.jsonl` mit `source: "receiver"`, `alive: true` und `packages` (Anzahl empfangener Pakete je Angebot seit dem letzten Herzschlag; alle konfigurierten `push`-Abos stehen auch bei `0` Paketen darin). Minuten ohne Herzschlag gelten in #78 als Ausfall, Minuten mit `0` Paketen werden nur bis `AFIR_CURSOR_MAX_AGE_MIN` überbrückt (siehe Datenabdeckung).

## Stammdaten-Parser (`parser/parse_static.py`)

Der statische Parser liest DATEX-II-v3-Stammdatenpakete (`aegiEnergyInfrastructureTablePublication`) ein und erzeugt zwei flache Tabellen (Ladepunkte und Ad-hoc-Tarife). Die Stammdaten werden vor den dynamischen Paketen (#74) benötigt, weil Statusmeldungen nur auf die internen `idG`-Kennungen verweisen.

| Funktion | Zweck |
|---|---|
| `load_payload(path_or_bytes)` | lädt ein JSON-Objekt aus einem Dateipfad (`.json`, `.json.gz`) oder aus rohen bzw. gzip-komprimierten Bytes (z. B. `record["body"].encode("utf-8", "surrogateescape")` aus `iter_raw`, #70); wird auch vom dynamischen Parser (#74) genutzt |
| `normalize_evse_id(value)` | normalisiert eine EVSE-ID nach ISO 15118 / eMI3 in Großbuchstaben mit `*`-Trennern nach Länder- und Betreiberkennung (`CC*OOO*E<Rest>`, z. B. `DEXXXE0000001` → `DE*XXX*E0000001`), behält bestehende `*` im `<Rest>` bei und liefert andere Werte unverändert getrimmt zurück |
| `parse_static(payload, offer_id)` | liefert `(points_df, tariffs_df)` mit festem Spaltenschema (`POINT_COLUMNS`, `TARIFF_COLUMNS`); fehlende optionale Felder werden `None`/`NaN`/`NaT`, nie `KeyError` |

**Ausgabespalten:**

- **`points_df` (Ladepunkte):** `offer_id`, `table_idg` (`energyInfrastructureTable[].idG`), `site_idg`, `station_idg`, `refill_point_idg`, `refill_point_version`, `evse_id`, `evse_id_source` (`evse_id`, `untyped_external_id`, `idg` oder `None`), `station_id_bnetza`, `operator_id`, `latitude`, `longitude`, `postcode`, `max_power_kw` (Maximum `maxPowerAtSocket / 1000`), `connector_types` (kommagetrennt, ohne Duplikate), `last_updated` (UTC).
- **`tariffs_df` (nur Ad-hoc-Tarife, `ratePolicy == "adHoc"`):** `offer_id`, `refill_point_idg`, `energy_rate_idg`, `position`, `rate_policy`, `currency`, `price_kwh`, `price_minute`, `price_session` (`basePrice` oder `flatRate`), `price_kwh_raw`, `price_minute_raw`, `price_session_raw`, `tax_included`, `tax_rate`, `tax_rate_assumed` (`bool`), `from_minute`, `to_minute`, `valid_from_time`, `valid_to_time`, `is_free`. Zusätzlich trägt `tariffs_df.attrs["skipped_price_types"]` die Zählung übersprungener Preisarten (`dict[str, int]`).

**Regeln aus den Live-Befunden (Tesla, EnBW, GLS Mobility, e-clearing.net):**

- **Profilversion:** `modelBaseVersionG` und `profileVersionG` werden per `INFO`-Log protokolliert und nicht geprüft (Tesla liefert `3.6` / `01-00-00G`, EnBW variiert die Schreibweise von `profileNameG`).
- **EVSE-ID und Normalform (#133):** Auswahlreihenfolge: (1) `externalIdentifier` mit `typeOfIdentifier == "evseId"` (`evse_id_source = "evse_id"`), (2) Rückfall auf einen Eintrag in `externalIdentifier` **ohne** `typeOfIdentifier`, wenn `identifier` dem eMI3-/ISO-15118-Muster `^[A-Z]{2}\*?[A-Z0-9]{3}\*?E[A-Z0-9*]{1,31}$` (Groß-/Kleinschreibung tolerant) entspricht (GLS Mobility, `evse_id_source = "untyped_external_id"` — Einträge mit einem anderen gesetzten `typeOfIdentifier` werden nie als EVSE-ID verwendet), (3) `idG`, wenn es mit zweistelligem Ländercode und `*` beginnt (`^[A-Z]{2}\*`, Tesla und EnBW, `evse_id_source = "idg"`). Jede erkannte EVSE-ID wird über `normalize_evse_id` in die Normalform `CC*OOO*E<Rest>` (Großbuchstaben, `*` im `<Rest>` unverändert für Rückwärtskompatibilität mit EnBW/Bestandsdaten) überführt. Ladepunkte ohne EVSE-ID bleiben mit `evse_id = None` und `evse_id_source = None` erhalten.
- **BNetzA-Stations-ID:** zuerst `stationIdBNetzA` an der Station, sonst ein rein numerisches `operatorIdBNetzA` direkt am Stationsobjekt (EnBW). Die Betreiberkennung im `operator`-Objekt (z. B. `ENB`) wird nicht als Stations-ID verwendet.
- **Koordinaten, PLZ, Betreiber-ID:** von der Station, mit Rückfall auf den Standort (`site`), falls an der Station nicht gesetzt.
- **Tarifebene und Zeitfenster:** Ad-hoc-Tarife werden zuerst am Ladepunkt gesucht und sonst von der Station auf alle ihre Ladepunkte vererbt (Tesla). Zeitabhängige Preise (`overallPeriod`/`validPeriod`/`recurringTimePeriodOfDay`) erzeugen eine Zeile je Zeitfenster (`valid_from_time`, `valid_to_time`); unterschiedliche Preistypen desselben Zeitfensters (z. B. `pricePerKWh` + `pricePerMinute` bei EnBW) stehen in derselben Zeile. Da `energyRate.idG` nicht eindeutig ist (EnBW: überall `adHoc`), bildet `(refill_point_idg, energy_rate_idg, position)` den eindeutigen Schlüssel.
- **Steuer, Rückfall-USt. und übersprungene Preisarten (#134):** Bei `taxIncluded = false` werden `price_kwh`, `price_minute` und `price_session` brutto gespeichert (`round(raw * (1 + taxRate / 100), 4)`). Fehlt `taxRate` bei einem Nettopreis (z. B. e-clearing.net), nimmt der Parser den Standard-USt.-Satz des Landes aus `COUNTRY_VAT_RATES` an (`DE` = `19.0 %` sowie Nachbarländer; Land aus `address.countryCode` der Station, sonst des Standorts, sonst Standard `DEFAULT_COUNTRY_CODE = "DE"` — nie aus `publicationCreator.country`), trägt den angewendeten Satz in `tax_rate` ein und markiert `tax_rate_assumed = True` (ein zusammenfassendes `INFO`-Log je Paket statt Einzelwarnungen). Nur wenn ein ausdrücklich gesetzter fremder Ländercode nicht in `COUNTRY_VAT_RATES` steht, warnt der Parser und lässt den Bruttowert leer (`NaN`), während der Rohwert in `price_*_raw` erhalten bleibt. Nicht abgebildete Preisarten (`other`, `parkingFee` oder fehlendes `priceType` als `missing`) werden weiter übersprungen, einmal je `energyPrice`-Eintrag in `tariffs_df.attrs["skipped_price_types"]` gezählt und einmal je Paket zusammengefasst protokolliert. `fromMinute` und `toMinute` aus `timeBasedApplicability` werden unverändert (inklusive `0`) übernommen. Bei `priceType = "free"` stehen `is_free = True` und alle drei Bruttopreise auf `0.0`.

## Status-Parser (`parser/parse_dynamic.py`)

Der dynamische Parser wandelt ein DATEX-II-v3-Statuspaket (`aegiEnergyInfrastructureStatusPublication`, Snapshot oder Delta) in eine flache Tabelle und Paket-Metadaten um. Er nutzt `load_payload` aus `parse_static.py` (#75).

| Funktion | Zweck |
|---|---|
| `parse_dynamic(payload, offer_id, fetched_at)` | liefert `(status_df, package_info)` mit festem Spaltenschema (`STATUS_COLUMNS`); `fetched_at` muss eine Zeitzone haben (sonst `ValueError`). Fehlende optionale Felder werden `None`/`NaN`, nie `KeyError` |

**Ausgabe:**

- **`package_info` (`dict`)** enthält `exchange_kind` (`snapshot` für `snapshotPull`/`snapshotPush` sowie für Statuspakete ohne `messageContainer`, `delta` für `deltaPull`/`deltaPush`, sonst `unknown` mit Warnung aus `messageContainer.exchangeInformation.exchangeContext.codedExchangeProtocol`), `without_message_container` (`bool`, `True` bei Statuspublikationen direkt unter `payload` ohne `messageContainer`), `publication_time` (UTC-Zeitstempel oder `None`), `fetched_at` (Abruf- oder Empfangszeit in UTC), `table_references` (IDs aus `tableReference[].idG`), `skipped_price_types` (`dict[str, int]` mit Zählung übersprungener Preisarten aus `energyRateUpdate`) und `payload_hash` (SHA-256 des normalisierten Paket-JSONs).
- **`status_df` (eine Zeile je Ladepunktstatus bzw. je `energyRateUpdate`):** `offer_id`, `refill_point_idg` (`reference.idG`), `refill_point_version` (`reference.versionG`), `raw_status` (`status.value`, bei `extendedG` der `extendedValueG`), `observed_at` (UTC), `energy_rate_idg`, `price_kwh`, `price_minute`, `price_session`, `currency`, `tax_rate_assumed` (`bool`, aus `energyRateUpdate`, sonst `False`/`None`/`NaN`). Eine `evse_id` wird hier bewusst **nicht** aufgelöst; die Zuordnung `refill_point_idg → evse_id` erfolgt in #77 über die Stammdaten.

**Regeln:**

- **Pakete ohne `messageContainer` (GP-JOULE-Variante, #132):** Liefert ein dynamisches Angebot die Statuspublikation (`aegiEnergyInfrastructureStatusPublication`) direkt unter `payload` ohne `messageContainer`, fehlt `codedExchangeProtocol` ganz. Der Parser behandelt solche Pakete als Gesamtabbild (`exchange_kind = "snapshot"`, `without_message_container = True`) und protokolliert einmal je Angebot und Lauf einen `INFO`-Hinweis. Pakete **mit** `messageContainer`, aber fehlendem oder unbekanntem `codedExchangeProtocol` sowie Pakete ohne Statuspublikation bleiben `unknown` mit Warnung.
- **Statusobjekte und Live-Varianten:** Unterstützt sowohl `aegiElectricChargingPointStatus` (Profil, Tesla) als auch `aegiRefillPointStatus` (EnBW). Profilversionen (`modelBaseVersionG`, `profileVersionG`) werden per `INFO`-Log protokolliert und nicht geprüft. `plannedRefillPointStatus` beschreibt keinen aktuellen Zustand und wird ignoriert. Statuswerte wie Teslas `occupied` bleiben unverändert in `raw_status` (Klassenabbildung folgt in #76).
- **Zeitstempel-Rückfallkette (`observed_at` in UTC):** `lastUpdated` am Ladepunkt → `lastUpdated` an der Station → `publicationTime` → `fetched_at`. Ungültige ISO-8601-Werte lösen eine Warnung aus und fallen auf die nächste Ebene zurück.
- **Preisänderungen (`energyRateUpdate`):** `pricePerKWh`, `pricePerMinute`, `basePrice`/`flatRate` (`price_session`) und `free` (`0.0` für ungesetzte Preisfelder) werden wie im Stammdaten-Parser verarbeitet (inklusive Netto-zu-Brutto-Umrechnung bei `taxIncluded = false`; fehlt `taxRate`, greift der Standard-Satz `DE` = `19 %` mit `tax_rate_assumed = True`, da Statuspakete keine Adresse tragen, #134). Nicht abgebildete Preisarten werden in `package_info["skipped_price_types"]` gezählt und höchstens einmal je Angebot und Preisart pro Lauf protokolliert. Ohne `energyRateUpdate` bleiben alle Preisfelder `None`/`NaN` und `tax_rate_assumed = False`.

## Statusklassen (`status.py`)

Die Tageswerte rechnen mit genau vier Statusklassen (`STATUS_CLASSES`): `occupied`, `available`, `out_of_order` und `unknown`. Die Abbildung folgt dem Mobilithek-AFIR-Profil (Kapitel 2.3, Tabelle 1) und den Live-Befunden.

| Symbol | Zweck |
|---|---|
| `STATUS_CLASSES` | Tupel der vier Zielklassen (`occupied`, `available`, `out_of_order`, `unknown`) |
| `STATUS_CLASS_MAP` | schreibgeschützte Zuordnungstabelle (`MappingProxyType`) aller 14 DATEX-II-Statuswerte auf ihre Zielklasse |
| `to_status_class(raw_status)` | bildet einen Rohstatus auf eine der vier Klassen ab; unbekannte oder fehlende Werte ergeben `unknown` und protokollieren genau einmal je Wert eine `WARNING` |

| DATEX-II-Wert | Klasse | Begründung |
|---|---|---|
| `available` | `available` | frei und nutzbar |
| `charging` | `occupied` | lädt; zählt in #80 als Belegung |
| `reserved` | `occupied` | für andere nicht nutzbar (in #80 keine Ladebelegung) |
| `blocked` | `occupied` | physisch blockiert, z. B. durch ein Fahrzeug (in #80 keine Ladebelegung) |
| `occupied` | `occupied` | laut Profil nicht zu verwenden, aber zulässig; zählt wegen des Tesla-Live-Befunds in #80 ebenfalls als Belegung |
| `faulted`, `outOfOrder`, `unavailable`, `outOfStock`, `inoperative` | `out_of_order` | Störung, keine Energie, nicht aktiv |
| `planned`, `removed` | `out_of_order` | nicht in Betrieb; werden in #89 getrennt gezählt, damit dauerhaft stillgelegte Punkte die Störungsquote nicht verzerren |
| `unknown`, `extendedG` | `unknown` | Zustand unbekannt oder nicht weiter spezifiziert (kein Warn-Log) |
| alle anderen / fehlende Werte | `unknown` | unbekannte Zeichenketten (auch aufgelöste `extendedValueG`) sowie `None`/`NaN` ergeben `unknown` plus einmalige Warnung im Log je Wert |

**Live-Befunde:** Tesla meldet `occupied` statt `charging` (und im Snapshot 78 % `unknown`), weshalb `occupied` in #80 ebenfalls als Belegung zählt; welcher Belegt-Wert ein Angebot verwendet, zeigt `raw_status` in `afir_events` (der Qualitätsbericht, #89, weist ihn nicht gesondert aus). EnBW meldete in der Stichprobe ausschließlich `available`, `charging` und `outOfOrder`.

## Datenabdeckung und Lücken (`coverage.py`)

Das Abdeckungsmodul liest das Abrufprotokoll (#71, einschließlich der Herzschläge des Push-Empfängers aus #96) für einen Kalendertag nach `Europe/Berlin` ein, bestimmt für jede Minute die Erreichbarkeit je dynamischem Angebot (#79) und meldet Kettenbrüche für die Zustandsfortschreibung (#77).

| Funktion | Zweck |
|---|---|
| `day_bounds_utc(day)` | liefert das halboffene UTC-Intervall `[start_utc, end_utc)` für einen Kalendertag in `Europe/Berlin` (23, 24 oder 25 Stunden bei Sommer-/Winterzeitumstellung) |
| `load_fetchlog(data_dir, day, margin_minutes=0)` | liest alle UTC-Stundendateien unter `raw/afir/fetchlog/date=YYYY-MM-DD/HHZ.jsonl`, die den Berliner Kalendertag berühren (inkl. der UTC-Vortagesstunden), mit `margin_minutes` zusätzlich die Stunden davor und danach (zum Überbrücken über Mitternacht); fehlende Dateien werden still übersprungen und zählen als Ausfall |
| `alive_minutes(fetchlog, day, cursor_max_age_min=None)` | liefert ein `DataFrame` (`offer_id`, `minute` in UTC, `alive` als `bool`) über alle 1380, 1440 oder 1500 Minuten des Tages je Angebot |
| `gaps(fetchlog, day, cursor_max_age_min=None)` | liefert ein `DataFrame` (`offer_id`, `gap_start`, `gap_end`, beide UTC) für jeden Kettenbruch des Tages |

**Regeln:**

- **Erreichbarkeit (`alive`):** Eine UTC-Minute ist für ein Angebot `alive = True`, wenn in dieser Minute mindestens ein Pull-Durchgang mit `final_outcome` `not_modified` oder `limit` endete oder ein Push-Herzschlag (`source == "receiver"`, `alive == True`) für das Angebot mindestens ein gespeichertes Paket zählte. Herzschlag-Minuten mit `0` Paketen sind ruhig, aber nicht `alive`: Nach einer Fehlzustellung pausiert die Mobilithek ein Push-Abo, während der Empfänger weiterläuft (09./10.12.2026: Tesla und Monta rund 15 h ohne Pakete bei 94,6 % Abdeckung). Ruhige Push-Minuten werden deshalb wie die Zeit zwischen zwei Pull-Abrufen nur bis `AFIR_CURSOR_MAX_AGE_MIN` überbrückt; eine längere Stille zählt als Ausfall (`unknown`), aber **nicht** als Kettenbruch in `gaps`: Nach einer Pause liefert die Mobilithek entweder den ganzen Puffer nach (EnBW am 10.12.2026, ohne Snapshot) oder beginnt mit einem Snapshot (Tesla und Monta, deren Puffer verworfen war). Ein Kettenbruch würde die Ladepunkte bis zum nächsten Snapshot ungültig machen, der bei Push sonst nicht kommt. Ein kleines Push-Abo, das nachts länger als diese Schwelle wirklich nichts meldet, verliert dadurch Abdeckung. Minuten **zwischen** zwei solchen Minuten sind ebenfalls `alive`, wenn sie höchstens `AFIR_CURSOR_MAX_AGE_MIN` Minuten auseinanderliegen und dazwischen kein fehlgeschlagener Abruf (`empty`, `unavailable`, `error`), kein Herzschlag mit `alive != True` und kein Zeiger-Reset liegt. Grund: Ein Pull-Durchgang über alle Abos dauert mehrere Minuten (live ca. 9 min), jedes Angebot steht also nur einmal pro Durchgang im Protokoll. Die Mobilithek puffert die Pakete in der Zwischenzeit, die Delta-Kette bleibt intakt (gleiche Schwelle wie bei `gaps`), der Zustand jeder Minute dazwischen ist also bekannt. Ohne diese Überbrückung lag `coverage_pct` am 08.12.2026 bei rund 12 % statt rund 96 %. Einträge aus dem Rand vor und nach dem Tag (`load_fetchlog(..., margin_minutes=...)`) überbrücken über Mitternacht; ausgegeben werden nur Angebote mit mindestens einem Eintrag im Tag. Fehlgeschlagene Abrufe, längere Pausen und Minuten ohne Protokoll zählen als Ausfall (`alive = False`).
- **Kettenbrüche (`gaps`):** Als Lücke gelten (1) zusammenhängende Ausfälle **strikt länger** als `AFIR_CURSOR_MAX_AGE_MIN` (Standard 60 Minuten, gelesen über `load_config()` oder optional per Parameter überschreibbar) als `[erste Ausfallminute, letzte Ausfallminute + 1 min]` sowie (2) jeder Durchgang mit `reset = True` als Zeitmarke `[run_at, run_at]`. Überlappende oder direkt aneinandergrenzende Lücken desselben Angebots werden zusammengeführt.
- **Nur dynamische Angebote:** Einträge mit `kind == "stat"` werden ignoriert, da statische Abos nur stündlich abgefragt werden und keine Status-Deltakette führen. Einträge außerhalb des Tages oder mit fehlendem bzw. zeitzonenlosem `run_at` werden übersprungen (letztere mit `WARNING`).

## Ereignisse und Endstand (`events.py`)

`build_events(packages, sites, rates, carry_in, *, gaps=None)` verarbeitet die Ergebnisse von `parse_dynamic` in Rohdatenreihenfolge und liefert `(events, carry_out)`. `sites` und `rates` stammen aus `parse_static`. `carry_in` ist der Endstand des Vortages oder `None` beim ersten Lauf. `gaps` nimmt die Intervalle aus `coverage.gaps` entgegen. Beim Lesen aus `iter_raw` erhält `parse_dynamic` die Zeit als `pd.Timestamp(record["fetched_at"])` oder bei Push-Paketen mit Nanosekundenauflösung als `pd.Timestamp(record["received_at"])`.

Beide Tabellen enthalten `evse_id`, `refill_point_idg`, `offer_id`, `ts` (UTC), `status_class`, `raw_status`, `price_kwh`, `price_minute`, `price_session`, `currency` und `tax_rate_assumed` (`bool`, #134; ältere Carry-in-Stände ohne diese Spalte werden als `False` gelesen). Ein Event trägt zusätzlich `source` (`snapshot`, `delta` oder `gap`). Der Endstand enthält je dynamischem Angebot und Ladepunkt `valid` und die aktive `energy_rate_idg`. Er speichert je Angebot den letzten Lückenbeginn, die Pakethashes dieses Laufs seit dem letzten Kettenbruch und die Tabellenreferenzen in `carry_out.attrs["afir_events"]`. Pandas erhält diese Metadaten beim Schreiben und Lesen mit `to_parquet` und `read_parquet`.

- Ein Snapshot setzt `valid = True` für die enthaltenen Ladepunkte. Ein Delta schreibt die enthaltenen Werte mit der bisherigen Gültigkeit fort. Ohne Carry-in startet ein per Delta beobachteter Ladepunkt mit `valid = False`. Änderungen an Statusklasse, Rohstatus, Preisbetrag oder Währung erzeugen Events. Ein Wechsel innerhalb einer Statusklasse (etwa `reserved` → `charging`) erzeugt also ebenfalls ein Event und aktualisiert den Rohstatus im Endstand; #80 braucht ihn, um Belegungen zu zählen. Der Pakethash erkennt identische Inhalte innerhalb derselben Kette im laufenden Tag und aus dem Vortag. Ältere Hashes werden nicht fortgeschrieben, damit der Endstand bei Angeboten ohne Lücke nicht täglich wächst.
- Am Lückenbeginn setzt ein `gap`-Event die beobachteten und mitgeführten Ladepunkte des Angebots sowie die Punkte aus den referenzierten Stammdatentabellen auf `unknown` und `valid = False`. Der nächste Snapshot markiert die enthaltenen Punkte bei Eingang wieder als gültig und erzeugt dafür jeweils ein Event. `package_info["fetched_at"]` ordnet das Paket relativ zum Lückenbeginn ein. Alte Paketmetadaten verwenden ersatzweise `publication_time` oder die späteste `observed_at`. Beobachtungen von vor dem letzten Kettenbruch erhalten nach dem Kettenbruch die Empfangszeit.
- Die EVSE-ID beobachteter Punkte wird über die Ladepunkt-ID aufgelöst. Bei getrennten statischen und dynamischen Angeboten genügt eine eindeutige ID über die statischen Angebote hinweg. Bei mehrfach vergebener ID entscheidet die Angebotskennung. Fehlende Stammdaten ergeben `evse_id = None`. Das Modul zählt solche beobachteten Ladepunkte im Log je Angebot. Punkte ohne neue Meldung behalten ihre EVSE-ID aus dem Carry-in.
- Der erste Ad-hoc-Tarif eines Ladepunkts liefert den Anfangspreis. Mehrere Zeilen desselben Tarifs liefern einen Anfangswert für Komponenten, deren Werte übereinstimmen. Ein Update kann über seine `energy_rate_idg` einen anderen Ad-hoc-Tarif auswählen. Liefert ein Paket mehrere passende Updates, hat der aktive Tarif Vorrang, falls das Paket ihn aktualisiert. Sonst bestimmt der erste passende Verweis den Tarif. Bei der Wiederherstellung per Snapshot und beim ersten Stammdatentreffer dient der passende Stammtarif als Preisbasis. Eine reine Preisänderung erhält die Publikationszeit, mit `observed_at` als Ersatz. Statusänderungen verwenden `observed_at`.

## Minuten, Auslastung und Belegungen je Tag (`daily.py`)

`state_minutes(events, carry_in, alive, day)` zählt für einen Kalendertag nach `Europe/Berlin` (1380, 1440 oder 1500 Minuten) je Angebot und `evse_id`, wie lange der Ladepunkt in jeder Statusklasse war, und leitet daraus Auslastung und Zahl der Ladevorgänge ab. `events` und `carry_in` stammen aus `build_events` (#77, `carry_in` ist der Endstand des Vortages oder `None`), `alive` aus `coverage.alive_minutes` (#78). Beide brauchen die Spalte `raw_status`.

Die Ausgabe hat die Spalten `evse_id`, `offer_id`, `occupied_min`, `available_min`, `out_of_order_min`, `unknown_min` (ganze Minuten), `coverage_pct`, `utilization_pct`, `utilization_0622_pct` und `occupancy_count` (`DAILY_COLUMNS`). Die vier Minutenspalten ergeben immer die Länge des Tages. `coverage_pct` ist der Anteil der Minuten, die nicht `unknown` sind, in Prozent. Die Spalte `date` und die weiteren Tagesgrößen ergänzt #82.

- **Auslastung:** `utilization_pct` = `occupied / (occupied + available) * 100`. `utilization_0622_pct` rechnet dasselbe nur für 06:00–22:00 Uhr Ortszeit (an Tagen mit Zeitumstellung ebenfalls 16 Stunden, weil die Uhr nachts umgestellt wird). Beide Werte sind `NaN`, wenn der Punkt an dem Tag (oder im Fenster) weder `occupied` noch `available` war. Gerechnet wird mit den genauen Sekunden vor dem Runden, nicht mit den gerundeten Minutenspalten. `reserved` und `blocked` zählen zur Klasse `occupied` und damit zur Auslastung.
- **Belegungen:** `occupancy_count` zählt die Ladevorgänge, die am Tag beginnen: ein Wechsel auf den Rohstatus `charging` (bei Tesla `occupied`, siehe `status.py`), der insgesamt mindestens 30 Sekunden dauert (Methodik des Lademarkt-Reports von ChargePointRadar). `reserved` und `blocked` sind keine Belegung, weil nicht geladen wird; `reserved` → `charging` zählt dagegen als Beginn. Zeit ohne bekannten Zustand (Lücke, ungültige Kette) beendet einen Ladevorgang nicht: `charging` → `unknown` → `charging` ist einer, und die 30 Sekunden gelten für die Summe der Ladezeiten. Preis-Events mitten im Laden teilen ihn nicht.
- **Kein Wechsel, keine Belegung:** Ein Ladevorgang aus dem Carry-in (über Mitternacht) zählt nur am Tag seines Beginns. Ein `charging`, dem kein bekannter anderer Zustand vorausgeht (erster Snapshot ohne gültigen Carry-in), ist kein beobachteter Wechsel und zählt nicht. Ein Ladevorgang, der bei Tagesende läuft, hat nur seine Dauer bis dahin für die 30 Sekunden; die Verfügbarkeit des Angebots (`alive`) spielt für die Zählung keine Rolle, denn der Wechsel wurde beobachtet.

**Regeln:**

- **Rechnung:** Intern in UTC und auf den Zeitstempel genau. Ein Zustand gilt bis zum nächsten Event desselben Punktes und wird an der Tagesgrenze geteilt. Die Events eines Punktes gelten in ihrer Reihenfolge in `events`, also so, wie `build_events` sie angewendet hat: Ein Event mit älterem `ts` als sein Vorgänger (etwa ein Delta kurz nach einem revalidierenden Snapshot) beginnt zur Zeit des Vorgängers. So endet der Tag im selben Zustand wie der Carry-out. Erst am Ende wird auf ganze Minuten gerundet, nach dem Verfahren des größten Rests, damit die Summe nicht um eine Minute abweicht.
- **Tagesbeginn:** Der Zustand ist der letzte Stand aus `carry_in`, aber nur mit `valid = True`. Ohne gültigen Carry-in ist der Punkt `unknown` bis zu seinem ersten Snapshot-Event. Ein Event vor Tagesbeginn setzt den Zustand ab Mitternacht: Ein Paket, das kurz nach Mitternacht abgerufen wird, kann einen Wechsel von vor Mitternacht melden, und nur der Lauf dieses Tages sieht das Paket (ebenso ein erster Snapshot mit altem `lastUpdated`).
- **Kettenbruch:** Ein `gap`-Event macht den Punkt `unknown` und ungültig. Deltas bis zum nächsten Snapshot-Event ändern daran nichts, denn die Statusklasse eines ungültigen Punktes bleibt `unknown` (das gilt auch für ein erstes Delta ohne Carry-in).
- **Ausfall des Angebots:** Minuten, in denen das Angebot laut `alive` nicht erreichbar war, zählen als `unknown`, auch innerhalb eines bekannten Zustands. Ein Angebot, das in `alive` fehlt, war nie erreichbar, der ganze Tag ist dann `unknown`.
- **Auswahl der Punkte:** Es zählen nur Events und Carry-in-Zeilen mit `evse_id` (die Zahl der übrigen gehört in den Qualitätsbericht, #89). Events nach dem Tagesende werden ignoriert. Ein Punkt erscheint, wenn er ein Event oder eine Carry-in-Zeile hat. `output.py` übernimmt dieselbe Auswahl für die Tageszeile. Dieselbe `evse_id` in zwei Angeboten ergibt zwei Zeilen.

## Preise je Tag (`prices.py`)

`daily_prices(events, carry_in, day)` fasst für einen Kalendertag nach `Europe/Berlin` je Angebot und `evse_id` die Ad-hoc-Preise zusammen. `events` und `carry_in` stammen aus `build_events` (#77, `carry_in` ist der Endstand des Vortages oder `None`) und brauchen die Spalten `price_kwh`, `price_minute`, `price_session` und `currency`. Die Funktion braucht kein `alive`: Ein Preis gilt unabhängig davon, ob das Angebot erreichbar war.

Die Ausgabe hat die Spalten `evse_id`, `offer_id`, `price_kwh_min`, `price_kwh_max`, `price_kwh_time_weighted`, `price_minute`, `price_session`, `currency`, `price_change_count` und `tax_rate_assumed` (`DAILY_PRICE_COLUMNS`). `tax_rate_assumed` ist `True`, wenn mindestens ein am Tag wirksamer Preis (Dauer > 0) mit angenommenem Länder-USt.-Satz berechnet wurde (#134), sonst `False` (auch bei fehlendem Preis oder verworfenen Mischwährungen); ein Wechsel nur von `tax_rate_assumed` bei gleichem Bruttopreis erhöht `price_change_count` nicht. Die Zeilen ergänzt #82 um `date` und die Minutenspalten aus `daily.py`; beide Tabellen haben denselben Schlüssel.

- **Preistypen:** Die Zuordnung der Schema-Preistypen machen die Parser (#75, #74): `pricePerKWh` → `price_kwh`, `pricePerMinute` → `price_minute`, `basePrice` und `flatRate` → `price_session`, `free` → alle Preise `0.0`. Der Anfangspreis stammt aus dem Stammdaten-Tarif, Änderungen aus den dynamischen Paketen; beides führt `build_events` im Endstand und in den Events zusammen (Netto-Preise sind dort bereits Brutto). `free` ist also ein Preis von 0 und kein fehlender Preis.
- **Gewichtung:** `price_kwh_time_weighted`, `price_minute` und `price_session` sind Mittelwerte, gewichtet mit der Dauer, in der der jeweilige Preis galt, auf vier Nachkommastellen gerundet (so viele haben die Brutto-Preise der Parser; das Runden entfernt nur Gleitkommarauschen). Jeder Betrag hat seine eigene bekannte Zeit. Zeit ohne bekannten Preis dieses Betrags (vor dem ersten Snapshot oder Tarif) geht nicht in die Gewichtung ein. Ein Punkt ohne Preis hat leere Werte, aber eine Zeile.
- **Spanne:** `price_kwh_min` und `price_kwh_max` sind der kleinste und der größte kWh-Preis, der am Tag galt. Ein Preis, der keine Zeit galt (ein älteres Event, das im selben Moment abgelöst wird, oder ein Preis vor Mitternacht, den ein Event ab Mitternacht ersetzt), zählt nicht mit.
- **Änderungen:** `price_change_count` zählt die Events des Tages, deren Betrag oder Währung vom bekannten Wert davor abweicht. Ein Preis, der erst bekannt wird (erster Snapshot, erster Tarif), ist keine Änderung, ebenso wenig ein Event, das den Preis wiederholt (Statuswechsel, `gap`, Revalidierung). Ein Event von vor Mitternacht, das erst nach Mitternacht ankommt, setzt den Preis ab Mitternacht, zählt aber nicht als Änderung dieses Tages.
- **Währung:** `currency` ist die Währung der Preise des Tages. Fehlt sie in einem Zustand, bleibt sie die des anderen. Galten Preise eines Punktes in mehr als einer Währung, schreibt das Modul eine Warnung (Zahl der Punkte und ein Beispiel) und setzt `currency` und alle Beträge auf `None`, denn Beträge in verschiedenen Währungen lassen sich weder mitteln noch vergleichen. `price_change_count` bleibt erhalten.
- **Zeitachse:** Wie in `daily.py`: Der Carry-in ist der Preis zu Tagesbeginn, ein Preis gilt bis zum nächsten Event desselben Punktes und wird an der Tagesgrenze geteilt (1380, 1440 oder 1500 Minuten). Die Events eines Punktes gelten in ihrer Reihenfolge; ein Event mit älterem `ts` als sein Vorgänger beginnt zur Zeit des Vorgängers, eines von vor dem Tag ab Mitternacht. `gap`-Events behalten den letzten Preis, ein Ausfall beendet ihn also nicht. Nur Punkte mit `evse_id` zählen, Events nach dem Tagesende werden ignoriert, und ein Punkt erscheint, wenn er ein Event oder eine Carry-in-Zeile hat.

## Tageszeile, Endstand und Stammdaten-Snapshot (`output.py`)

| Funktion | Zweck |
|---|---|
| `merge_daily(minutes, prices, day)` | Verknüpft `state_minutes` und `daily_prices` für denselben Berliner Kalendertag über `(offer_id, evse_id)`, prüft, dass jede Kombination in beiden Tabellen genau einmal vorkommt, und ergänzt `date`. |
| `write_daily(df, base_path, day)` | Schreibt die Tageszeilen aus `merge_daily` nach `curated/afir_daily/date=YYYY-MM-DD/daily.parquet`. |
| `write_state(df, base_path, day)` | Schreibt `carry_out` aus `build_events` nach `state/afir_state/date=YYYY-MM-DD/state.parquet`. Am Folgetag wird dieser Endstand als Carry-in gelesen. |
| `write_sites(df, base_path, day)` | Schreibt den täglichen Stammdaten-Snapshot (#85) aller statischen Angebote nach `curated/afir_sites/snapshot_date=YYYY-MM-DD/sites.parquet`. |

`base_path` bezeichnet das lokale Datenverzeichnis (`AFIR_DATA_DIR`). Die Writer liefern den Pfad der geschriebenen ZSTD-Parquet-Datei. Sie bauen die neue Tagespartition zuerst unter `<base_path>/.staging/` außerhalb der Dataset-Ordner (`fsync` auf Datei und Staging-Verzeichnis) und veröffentlichen sie atomar per `os.rename` bzw. `renameat2(..., RENAME_EXCHANGE)`, sodass Leser und Abstürze nie alte und neue Dateien gemischt sehen. Jeder Lauf sperrt sein Staging-Verzeichnis per `flock`; der nächste Lauf räumt verwaiste Staging-Reste abgestürzter Läufe auf, ohne aktive parallele Writer zu stören.

`DAILY_SCHEMA` speichert das Datum als `date32`, Minuten und Zähler als `int32`, Anteile und Preise als `float64`, `tax_rate_assumed` als `bool` (#134) und Kennungen und Währung als Strings. Mehrere Partitionen lassen sich mit `pd.read_parquet(..., partitioning=None)` einlesen, sodass die Spalte `date` aus den Dateien stammt. `STATE_SCHEMA` erhält unter anderem `ts` als UTC-Zeitstempel sowie `tax_rate_assumed` und `valid` als boolesche Werte. `pandas.read_parquet` stellt beim Einlesen des Endstands auch `DataFrame.attrs["afir_events"]` für die Zustandsfortschreibung wieder her. `SITES_SCHEMA` übernimmt alle 16 Spalten aus `parse_static.POINT_COLUMNS` (#75, #133, insbesondere `refill_point_idg`, `evse_id`, `evse_id_source`, `station_id_bnetza`, Koordinaten, Leistung und `last_updated` in UTC) sowie die 7 Anreicherungsspalten aus `sites.py` (#86: `ags`, `kreis`, `bundesland`, `bnetza_ladestation_id`, `bnetza_ladepunkt_id`, `match_method`, `match_distance_m`); nur `offer_id` ist nicht-nullbar, damit unvollständige Stammdaten-Datensätze und Läufe ohne R2-Erreichbarkeit erhalten bleiben.

## Kreiszuordnung (AGS) und BNetzA-Verknüpfung (`sites.py`)

`sites.py` reichert den täglichen Stammdaten-Snapshot `afir_sites` für Dashboard-Filter, Kreiskarten (#87) und den Abgleich mit dem BNetzA-Ladesäulenregister an (#86):

| Symbol | Zweck |
|---|---|
| `enrich_ags(sites)` | wendet `add_ags` aus `etl/bnetza/update_data.py` direkt auf `afir_sites` an und ergänzt `ags` (5-stellig), `kreis` (`GEN` aus `VG250_KRS.shp`) und `bundesland` (aus den ersten beiden AGS-Ziffern `SN_L`) |
| `load_bnetza_register()` | lädt das BNetzA-Register über `read_parquet(CHARGING_KEY)` aus `etl/r2_storage.py`; bei fehlenden Zugangsdaten, Netzwerkfehlern oder fehlendem Objekt warnt die Funktion und liefert `None`, sodass der Tageslauf weitergeht |
| `match_bnetza(sites, register)` | verknüpft Ladepunkte mit dem BNetzA-Register und ergänzt `bnetza_ladestation_id`, `bnetza_ladepunkt_id`, `match_method` (`station_id\|coords\|none`) und `match_distance_m` |
| `enrich_sites(sites, register=None)` | führt `enrich_ags` und anschließend `match_bnetza` aus |
| `match_summary(sites)` | berechnet je `offer_id` die Trefferquoten nach Methode und Ladepunkt-Ebene (Protokollierung im Log und Grundlage für #89) |

**Regeln und Konstanten:**

- **Kreise (`VG250_KRS.shp`):** Nutzt die bestehende Hilfsfunktion `add_ags` ohne Kopie. Ladepunkte ohne gültige Koordinaten, auf der Polygongrenze oder außerhalb Deutschlands bleiben als Zeilen erhalten und bekommen `ags = None`, `kreis = None`, `bundesland = None`.
- **Ohne R2-Zugriff:** Ist `register` `None` (R2 nicht erreichbar oder leer), bleiben alle vier BNetzA-Spalten (`bnetza_ladestation_id`, `bnetza_ladepunkt_id`, `match_method`, `match_distance_m`) `None`/`NaN`, während `ags`/`kreis`/`bundesland` weiterhin berechnet werden.
- **Stufe 1 (Stations-ID):** Prüft zunächst das numerische BNetzA-Format (`STATION_ID_FORMAT_RE = ^[0-9]+$`) auf beiden Seiten und schlägt `station_id_bnetza` gegen `ladestation_id` im Register nach (EnBW-Live-Befund: 5.373 von 5.442 Stationen direkt getroffen). Fehlt eine gültig formatierte ID im Register, bleibt die Station `none` (kein falscher Rückgriff auf eine fremde Nachbarstation); bei nicht-numerischem Format folgt eine Warnung und Rückfall auf Stufe 2.
- **Stufe 2 (Koordinaten, z. B. Tesla ohne `station_id_bnetza`):** Sucht über einen nach Breitengrad sortierten Index alle Register-Stationen im Umkreis `COORDS_MATCH_RADIUS_M = 50.0` m (Haversine) mit passender Leistungsklasse (`HPC_THRESHOLD_KW = 150.0`, `SCHNELL_THRESHOLD_KW = 22.0`, Rückfall auf `ArtLadeeinrichtung`) und übereinstimmendem Betreiber (`operators_match` gegen `BetreiberBereinigt`: Rechtsformen entfernt, Umlaut-Normalisierung, CPO-Kürzel-Tabelle `OPERATOR_CODE_ALIASES` wie `DE*TSL` → `tesla`, exakter Token-Abgleich und `SequenceMatcher` ab `OPERATOR_FUZZY_MIN_LEN = 5` mit `OPERATOR_MIN_SIMILARITY = 0.75`). Bei mehreren Kandidaten im Radius grenzt zuerst eine übereinstimmende `PLZ` ein, danach gewinnt die kürzeste Distanz.
- **Ladepunkt-Ebene:** Mehrfach-Steckerzeilen des offiziellen API-Registers (`<evse_key>#<connector_type>`) werden vorab je EVSE auf ihre Maximalleistung verdichtet. Innerhalb einer getroffenen Station werden zuerst eindeutige `evse_id`-Treffer zugeordnet (normalisiert und `*`-unabhängig verglichen, #133); für die übrigen Ladepunkte muss die Anzahl übereinstimmen und die Leistung innerhalb `max(POWER_MATCH_ABS_TOL_KW = 1.0, POWER_MATCH_REL_TOL = 0.05)` genau einen Partner treffen. Ist die Zuordnung mehrdeutig (z. B. mehrere baugleiche 250-kW-Stalls bei Tesla) oder weicht die Anzahl ab, bleibt es bei der Stationszuordnung (`bnetza_ladepunkt_id = None`).
- **Kennzahlen im Log:** `match_bnetza` protokolliert je Angebot (`offer_id`) Gesamtzahl sowie Anzahl und Prozentanteil für `station_id`, `coords`, `none` und `point_matched`.

## Serving-Aggregate (`serving.py`)

`serving.py` berechnet aus den kuratierten Tabellen `curated/afir_daily/` und `curated/afir_sites/` über DuckDB-SQL zwei kleine Dashboard-Dateien mit der **gesamten Historie** (#87; nur diese Dateien gehen in #94 nach Cloudflare R2):

| Datei | Schlüssel | Spalten |
|---|---|---|
| `serving/afir_kreis_day.parquet` | `date`, `ags`, `max_power_class` (`AC`, `DC`, `HPC`) | `evse_count`, `utilization_pct`, `utilization_0622_pct`, `occupancy_count`, `median_price_kwh`, `mean_coverage_pct` |
| `serving/afir_operator_day.parquet` | `date`, `operator_id` | `evse_count`, `utilization_pct`, `out_of_order_pct`, `median_price_kwh`, `mean_coverage_pct` |

| Symbol | Zweck |
|---|---|
| `build_serving(data_dir, *, min_coverage_pct=MIN_COVERAGE_PCT)` | rechnet beide Serving-Dateien über alle gültigen Partitionen neu, ersetzt sie atomar als Ganzes (ZSTD über `.staging/` + `os.replace`) und liefert `ServingResult(kreis_path, operator_path, kreis_rows, operator_rows)` |
| `MIN_COVERAGE_PCT` | Abdeckungsschwelle `80.0` (%), ab der ein Ladepunkt in Auslastung und Medianpreis eingeht |
| `KREIS_DAY_SCHEMA` / `OPERATOR_DAY_SCHEMA` | feste PyArrow-Schemata für beide Parquet-Dateien (sortiert nach `date`, `ags`, `max_power_class` bzw. `date`, `operator_id`) |

**Regeln:**

- **Verknüpfung `afir_daily` ↔ `afir_sites`:** Jeder Tag `date` nutzt den jeweils neuesten Stammdaten-Snapshot `snapshot_date <= date` (aus dem Hive-Verzeichnisnamen von `curated/afir_sites/`). Der Join erfolgt über `evse_id`, weil statische und dynamische Mobilithek-Angebote unterschiedliche `offer_id`-Werte haben; bei mehrfachen Einträgen derselben `evse_id` gewinnt eine übereinstimmende `offer_id` (danach deterministisch `offer_id`, `refill_point_idg`), sodass Zähler und Summen nie vervielfacht werden.
- **Leistungsklassen (`max_power_class`):** Übernimmt die Schwellen aus `sites.py` / `01_app/config.py`: `max_power_kw >= 150.0` → `HPC`, `> 22.0` → `DC`, `> 0` bis `<= 22.0` → `AC`. Ladepunkte ohne gültige Leistung oder ohne `ags` fehlen in `afir_kreis_day`, bleiben aber in `afir_operator_day` erhalten (und umgekehrt bei fehlender `operator_id`).
- **80-%-Schwelle und Gewichtung:** Nur Ladepunkte mit `coverage_pct >= MIN_COVERAGE_PCT` (`80.0`) gehen in `utilization_pct`, `utilization_0622_pct` und `median_price_kwh` (Median von `price_kwh_time_weighted`, inklusive `0.0` bei kostenlosem Laden) ein. Beide Auslastungen werden mit den gültigen Nutzungsminuten `occupied_min + available_min` gewichtet (`out_of_order_min` blähen das Auslastungsgewicht nicht auf; Punkte mit `utilization_0622_pct = NULL` entfallen auch im 06–22-Nenner). `evse_count`, `occupancy_count` (Summe), `mean_coverage_pct` und `out_of_order_pct` (`SUM(out_of_order_min) * 100 / SUM(occupied_min + available_min + out_of_order_min)`, Anteil an den bekannten Minuten) umfassen alle Ladepunkte der Gruppe.
- **Leere Bestände:** Fehlen `curated/afir_daily/` oder `curated/afir_sites/` oder sind sie leer, schreibt `build_serving` gültige leere ZSTD-Parquet-Dateien mit den Zielschemata; ungültige oder fremde Verzeichnisse sowie Symlinks werden ignoriert.
- **Ältere Schemata und Speicher:** Beide Bestände werden mit `union_by_name=true` gelesen, damit Partitionen aus der Zeit vor einer Schemaerweiterung (z. B. `afir_sites` vor #86 ohne `ags`) als `NULL`-Spalten einfließen, statt den Lauf abzubrechen. Überschreitet DuckDB sein Speicherlimit, lagert es nach `<data_dir>/.staging/write-*/duckdb_tmp` aus (nicht ins Arbeitsverzeichnis, das im Container nicht beschreibbar ist); das Verzeichnis wird danach gelöscht.

## Qualitätsbericht (`quality.py`)

Der Qualitätsbericht macht sichtbar, welche Betreiber brauchbare Daten liefern (#89). `build_day` schreibt je Berliner Tag eine Zeile **je dynamischem Angebot** nach `curated/afir_quality/date=YYYY-MM-DD/quality.parquet` (ZSTD, `QUALITY_SCHEMA`). Es zählen alle Angebote, die der Tag verarbeitet (Rohdaten, Carry-in oder Abrufprotokoll); rein statische Angebote haben keine Zeile. Die Datei bleibt lokal und geht nicht nach R2.

| Funktion | Zweck |
|---|---|
| `stream_facts(events, carry_in, snapshots, deltas, snapshots_without_container=0, skipped_price_types=None)` | zählt während der Verarbeitung eines Angebots, was danach nicht mehr im Speicher liegt (Events, Pakete inklusive Snapshots ohne `messageContainer`, übersprungene Preisarten aus dynamischen Updates, `planned`/`removed`); `build_day` ruft sie je Angebot auf |
| `build_quality(day, facts, daily, state, sites, fetchlog, *, static_skipped_price_types=None)` | berechnet die Zeilen aller Angebote aus den fertigen Tagestabellen, dem Abrufprotokoll und den statisch übersprungenen Preisarten |
| `write_quality(df, base_path, day)` | schreibt die Partition atomar wie die anderen Tagestabellen; eine Wiederholung ersetzt sie, eine Zeile mit anderem `date` löst `ValueError` aus |
| `log_worst_offers(quality, count=5)` | loggt die Angebote mit der niedrigsten mittleren Abdeckung |

| Spalte | Inhalt |
|---|---|
| `date`, `offer_id` | Schlüssel |
| `evse_count` | Zeilen des Angebots in `afir_daily` (Ladepunkte mit `evse_id`) |
| `mean_coverage_pct` | Mittel von `coverage_pct` über diese Zeilen, `NULL` ohne Zeile |
| `unknown_pct` | Anteil der Minuten in `unknown` an allen Minuten dieser Zeilen |
| `event_count` | Zeilen des Angebots in `afir_events` (inklusive `gap`-Events) |
| `points_without_price` | Zeilen ohne kWh-, Minuten- und Sitzungspreis (`free` ist ein Preis von 0, kein fehlender) |
| `skipped_price_count` | Gesamtzahl übersprungener nicht abgebildeter `energyPrice`-Einträge (statische Stammdaten der verknüpften Angebote + dynamische `energyRateUpdate`s des Tages, #134) |
| `skipped_price_types` | JSON-Objekt mit Anzahl je übersprungener Preisart (alphabetisch sortiert, z. B. `{"other":12,"parkingFee":1}`), `NULL` bei `0` (#134) |
| `status_without_master` | Ladepunkte des Endstands, für die keine Stammdatenzeile gefunden wird |
| `points_without_evse_id` | Ladepunkte mit Stammdatenzeile, aber ohne EVSE-ID; sie fehlen in `afir_daily` |
| `evse_id_fallback_pct` | Anteil (%) der aufgelösten EVSE-IDs des Angebots aus dem Rückfall ohne `typeOfIdentifier` (`evse_id_source = "untyped_external_id"`, #133); `NULL` ohne aufgelöste EVSE-IDs oder Herkunftsangabe |
| `station_id_bnetza_pct` | Anteil der Ladepunkte mit Stammdatenzeile, deren `station_id_bnetza` im BNetzA-Register gefunden wurde (`match_method = station_id`, #86); `NULL` ohne Register oder Stammdaten |
| `planned_points`, `removed_points` | Ladepunkte, die am Tag oder im Carry-in `planned` bzw. `removed` gemeldet haben; sie zählen in `afir_daily` als `out_of_order` und verzerren die Störungsquote, wenn sie dauerhaft stillgelegt sind |
| `snapshot_count`, `delta_count` | gelesene Snapshots (inklusive Pakete ohne `messageContainer`) und Deltas des Tages |
| `snapshots_without_container` | davon gelesene Statuspakete ohne `messageContainer` (#132), die als Snapshot verarbeitet wurden |
| `limit_unavailable_pct` | Anteil der Pull-Durchgänge des Tages mit `final_outcome` `limit` oder `unavailable`, `NULL` ohne Durchgang (Push-Angebote) |
| `minutes_since_data` | Minuten vom letzten Durchgang (oder Push-Herzschlag) mit gespeicherten Paketen bis zum Tagesende, `NULL` wenn der Tag kein Paket brachte |

**Regeln:**

- **Stammdaten eines dynamischen Angebots:** Statische und dynamische Daten stammen meist aus verschiedenen Angeboten. Die Zuordnung läuft deshalb wie in `build_events` über die Ladepunkt-ID (`refill_point_idg`) der Punkte des Endstands: eine Zeile des Angebots selbst gewinnt, sonst muss die ID in genau einem statischen Angebot vorkommen (mehrdeutige IDs ergeben keinen Treffer). `status_without_master` und `points_without_evse_id` überlappen deshalb nicht: Der erste zählt fehlende Stammdaten, der zweite Stammdaten ohne EVSE-ID. Stammdaten, die das Statusangebot nie meldet, bleiben unberücksichtigt.
- **Abrufprotokoll:** Zählt nur Einträge mit `kind != "stat"` im Berliner Tag (wie `coverage.py`). Ein ruhiger Feed, der nur bei Änderungen Pakete liefert, kann einen hohen Wert in `minutes_since_data` haben, ohne gestört zu sein; der Wert gehört zusammen mit `mean_coverage_pct` und `limit_unavailable_pct` gelesen.
- **Schlechteste Abdeckung:** `build_day` loggt am Ende eines Tages eine `INFO`-Zeile `Worst AFIR coverage on <Tag>: <offer_id>=<Abdeckung> (evse=<n>), ...` mit höchstens 5 Angeboten, aufsteigend nach `mean_coverage_pct`. Ein Angebot ohne Ladepunktzeile hat keine Abdeckung (`n/a`) und steht zuerst, denn es hat nichts Brauchbares geliefert.
- **Reihenfolge in `build_day`:** Der Bericht entsteht nach `afir_sites` und vor den Serving-Aggregaten; ein Schreibfehler (`OSError`) bricht den Tag ab, bevor `state/last_built_day` vorrückt.

## Upload nach R2 (`publish.py`)

`publish.py` lädt die beiden Serving-Dateien aus `<AFIR_DATA_DIR>/serving/` (#87), die Tageswerte je Ladepunkt aus `curated/afir_daily/` und den neuesten Stammdaten-Stand aus `curated/afir_sites/` nach Cloudflare R2, damit das Dashboard auf Streamlit Cloud sie lesen kann (#94). Rohdaten, `afir_events`, `afir_quality` und `state/` bleiben auf `hal`. Aufruf über `python -m etl.afir.publish [--dry-run] [--data-dir <Pfad>]` (lädt beides); der Tagesdienst (#88) ruft `publish_serving` und danach `publish_curated` einmal nach allen nachgeholten Tagen auf, jeweils mit eigener Fehlerbehandlung. `build_day` lädt bewusst nichts hoch, damit ein Nachholen über mehrere Tage nicht je Tag hochlädt und ein fehlgeschlagener Upload `state/last_built_day` nicht blockiert.

| Symbol | Zweck |
|---|---|
| `publish_serving(serving_dir, prefix="afir/", *, dry_run=False)` | prüft beide Dateien gegen die aktuellen R2-Objekte und lädt sie danach als `afir/afir_kreis_day.parquet` und `afir/afir_operator_day.parquet` hoch; liefert die hochgeladenen Objektschlüssel (leer bei Überspringen und `dry_run`) |
| `publish_curated(data_dir, prefix="afir/", *, dry_run=False)` | lädt jeden Tag aus `curated/afir_daily/` als `afir/daily/date=YYYY-MM-DD/daily.parquet` hoch, der in R2 fehlt oder auf `hal` nach seinem Upload neu geschrieben wurde (ältester zuerst), danach den neuesten Stand aus `curated/afir_sites/` als `afir/afir_sites.parquet`, falls er neuer ist als das Objekt; liefert die hochgeladenen Objektschlüssel |
| `main(argv)` | CLI: Exit-Code `0` bei Erfolg oder übersprungenem Upload, `1` bei fehlgeschlagener Prüfung oder fehlgeschlagenem Upload, `2` bei ungültiger Konfiguration |

**Zugangsdaten:** `AFIR_R2_ENDPOINT`, `AFIR_R2_BUCKET`, `AFIR_R2_ACCESS_KEY_ID`, `AFIR_R2_SECRET_ACCESS_KEY` (Vorlage: [`deploy/.env.example`](deploy/.env.example), ohne Werte). Das sind eigene Variablen, nicht die `R2_*` der GitHub-Workflows; sie laufen über `env_prefix="AFIR_R2"` durch `etl/r2_storage.py`.

**Regeln:**

- **Ohne Bucket kein Upload:** Ist `AFIR_R2_BUCKET` nicht gesetzt oder leer, überspringt `publish_serving` den Upload mit einem Log-Hinweis und ohne Fehler (Tests, Betrieb vor der Freigabe). Fehlt bei gesetztem Bucket eine der anderen drei Variablen, wirft es `ConfigError` mit den Namen.
- **Erst prüfen, dann überschreiben:** Beide Dateien werden gegen ihre aktuellen R2-Objekte geprüft, bevor eine hochgeladen wird (`check_plausible` aus `etl/r2_storage.py`). Eine neue Datei darf nicht leer sein und nicht weniger **Tage** (`date`) und nicht weniger **Kreise** (`ags`, bei der Betreiberdatei `operator_id`) enthalten als die alte. Anders als die 90 %-Toleranz der Ladepunkt-Datei gilt hier keine Toleranz, weil die Dateien die gesamte Historie enthalten und nur wachsen. Schlägt eine Prüfung fehl, wirft die Funktion `ValueError` und lädt nichts hoch; die alten Objekte bleiben. Gibt es noch kein Objekt, entfällt der Vergleich, die Datei darf aber nicht leer sein.
- **Datenstand:** Das Objekt-Metadatum `datenstand` ist der letzte Tag (`date`) in der jeweiligen Datei als `YYYY-MM-DD`, wie bei der Ladepunkt-Datei.
- **Feste Objektnamen:** `prefix` (mit abschließendem `/`) plus Dateiname; ein Upload ersetzt das alte Objekt, es sammeln sich keine Versionen an. R2 bekommt die Dateien über pandas neu serialisiert; die Spaltentypen (`date32`, `int32`, `float64`) bleiben erhalten, die Kompression ist Snappy statt ZSTD.
- **Tageswerte und Stammdaten:** Ein Objekt je Tag, damit das Dashboard nur die Tage lädt, die es braucht (rund 2,5 MB je Tag, etwa 1 GB im Jahr). „Neu geschrieben“ heißt: die lokale Datei ist jünger als `LastModified` des Objekts (2 s Toleranz, weil R2 nur ganze Sekunden speichert). So holt der nächste Lauf fehlgeschlagene Tage nach und sendet nach einem manuellen `build_day` den neu gebauten Tag erneut. Jede Datei darf nicht leer sein und muss mindestens 90 % der Ladepunkte (`evse_id`) des Objekts behalten, das sie ersetzt; der erste fehlgeschlagene Tag beendet den Lauf mit `ValueError`. Ein leerer Tag, der noch nicht in R2 liegt (z. B. der Tag vor der ersten Lieferung), wird mit einer Warnung übersprungen; ein vorhandenes Objekt ersetzt eine leere Datei nie. Die CLI führt beide Uploads unabhängig voneinander aus und meldet je Schritt `Serving upload failed` bzw. `Curated upload failed` (Exit-Code `1`). `datenstand` ist der Tag bzw. das Datum des Stammdaten-Stands.
- **`--dry-run`:** liest die R2-Objekte und führt alle Prüfungen aus, lädt aber nichts hoch und loggt je Datei Schlüssel, Zeilenzahl und `datenstand`. Ein fehlschlagender Vergleich bricht auch hier ab.

## Aufbewahrung der Rohdaten (`retention.py`)

Rohdaten wachsen auf `hal` um etwa 0,2 GB pro Tag (Startwert 14 Tage ≈ 3 GB). `retention.py` löscht alte Rohdatenpartitionen nach der Aufbereitung. Aufruf über `python -m etl.afir.retention [--dry-run] [--data-dir <Pfad>]` sowie automatisch am Ende jedes Tageslaufs (#88).

| Funktion / Konstante | Zweck |
|---|---|
| `cleanup_raw(data_dir, *, retention_days=None, dry_run=False, now=None)` | prüft `raw/afir/{dyn,stat,fetchlog}/.../date=<UTC>/` und löscht abgelaufene, vollständig aufbereitete Partitionen; liefert `RetentionResult(deleted, kept, bytes_freed, dry_run, last_built_day, cutoff_utc_day)` |
| `berlin_days_for_utc_day(utc_day)` | liefert `(first_berlin_day, last_berlin_day)` für einen UTC-Kalendertag in `Europe/Berlin` |
| `read_last_built_day(data_dir)` | liest das ISO-Datum (`YYYY-MM-DD`) aus `state/last_built_day`; bei fehlender oder ungültiger Datei liefert die Funktion `None` und schützt damit die Rohdaten |
| `resolve_retention_days(env=None, retention_days=None)` | liest `AFIR_RAW_RETENTION_DAYS` (Standard `14`, ganze Zahl ≥ 1; sonst `ConfigError`, CLI Exit-Code `2`) |

**Regeln:**

- **Alter:** Eine Partition `date=<UTC>` ist erst löschbar, wenn ihr UTC-Datum **strikt älter** als `AFIR_RAW_RETENTION_DAYS` relativ zum aktuellen UTC-Tag ist (`utc_day < today_utc - retention_days`; am Grenztag genau `retention_days` alt bleibt sie erhalten).
- **Berliner Tagesüberlappung (`state/last_built_day`):** Da `Europe/Berlin` ganzjährig vor UTC liegt (UTC+1 / UTC+2), berührt jeder UTC-Tag `U` sowohl den Berliner Tag `U` als auch den Berliner Folgetag `U + 1` (ab 22:00 bzw. 23:00 UTC). Eine UTC-Partition wird daher **nur** gelöscht, wenn `last_built_day >= U + 1`. Fehlt `state/last_built_day` oder ist die Datei defekt, wird nichts gelöscht.
- **Neuestes statisches Paket je Angebot:** Unter `raw/afir/stat/offer_id=<offer_id>/` wird die jeweils neueste bereits aufbereitete `date=<UTC>`-Partition mit mindestens einem lesbaren Rohpaket (`*.jsonl.gz` mit gültigem, nicht-leerem Datensatz) nie gelöscht, auch wenn sie älter als `AFIR_RAW_RETENTION_DAYS` ist (Stammdaten ändern sich selten, werden aber für spätere Tagesläufe und Nachholvorgänge gebraucht). Leere oder beschädigte `date=<UTC>`-Verzeichnisse ohne lesbares Paket zählen nicht und verdrängen keinen älteren gültigen Stand.
- **Probelauf (`--dry-run`):** Protokolliert alle löschbaren Partitionen und ihre Byte-Größe, entfernt aber nichts auf der Platte. Symlinks, fremde Verzeichnisnamen und alles außerhalb von `raw/afir/{dyn,stat,fetchlog}` bleiben unberührt.

### Optionale Aufbewahrung der Ereignisse

Mit leerem oder fehlendem `AFIR_EVENTS_RETENTION_DAYS` behält der Tagesdienst alle Ereignisse. Eine ganze Zahl ≥ 1 aktiviert `cleanup_events(data_dir, today)` nach der Rohdaten-Aufbewahrung. Ein Berliner Kalendertag ist löschbar, wenn er strikt älter als die Frist ist und sein `curated/afir_daily/date=YYYY-MM-DD/daily.parquet` vorliegt. Die Löschung erfasst `curated/afir_events/date=YYYY-MM-DD/` und die einzelne Tagesdatei `curated/afir_events/year=YYYY/month=MM/events_YYYY-MM-DD.parquet`.

Der Tagesdienst führt die vollständige Historie in `curated/afir_daily/` und `serving/` fort. Der Aufruf `python -m etl.afir.retention` gilt für Rohdaten.

## Tagesaufbereitung (`build_day.py`)

Ein Befehl führt die komplette Aufbereitung für einen Berliner Kalendertag oder einen Zeitraum aus — Grundlage für den täglichen Dienst (#88) und manuelle Neuberechnungen:

```bash
uv run python -m etl.afir.build_day --date 2026-12-01 [--until 2026-12-07] [--data-dir /data]
```

| Funktion / Typ | Zweck |
|---|---|
| `build_day(day, data_dir)` | verarbeitet genau einen Kalendertag nach `Europe/Berlin` und liefert ein `DaySummary` mit Zählern, mittlerer Abdeckung, Laufzeit und geschriebenen Dateipfaden |
| `build_range(start_day, until_day, data_dir)` | verarbeitet einen inklusiven Zeitraum aufeinanderfolgender Berliner Tage in chronologischer Reihenfolge |
| `EVENT_SCHEMA` | Arrow-Schema für `curated/afir_events/` (identisch zu `events.EVENT_COLUMNS`, ZSTD) |
| `main(argv=None)` | CLI-Einstiegspunkt (`--date`, optional `--until`, optional `--data-dir` als Vorrang vor `AFIR_DATA_DIR`, Standard `/data`; Exit-Code `2` bei ungültigen Argumenten oder ungültiger Konfiguration) |

**Ablauf je Berliner Tag:**

1. **Stammdaten und Snapshot-Fortschreibung (#75, #85):** Durchsucht `raw/afir/stat/offer_id=<offer_id>/date=<UTC>/<HH>Z.jsonl.gz` rückwärts bis zum exklusiven Tagesende (`end_utc`) und liest je statischem Angebot nur das neueste lesbare JSON-Paket. Korrupte Datensätze werden mit `WARNING` übersprungen; echte Dateisystemfehler (`OSError`) brechen den Lauf ab. Hat ein statisches Angebot nach dem Vortages-Snapshot unter `curated/afir_sites/snapshot_date=<YYYY-MM-DD>/sites.parquet` (streng vor dem laufenden Tag) kein neueres Rohpaket erhalten, übernimmt `build_day` seinen Ladepunktstand aus diesem letzten Snapshot (so bleiben Wiederholungen und Nachläufe idempotent und ziehen keine späteren Snapshots heran, während neuere Rohpakete nach übersprungenen Bautagen weiterhin greifen); ältere Rohpakete liefern weiterhin die Tariftabelle für `build_events`. Der zusammengeführte Stand (alle Spalten aus #75, sortiert nach `offer_id` und `refill_point_idg`) dient am selben Tag als Zuordnungstabelle für #77 und wird als neuer Tagessnapshot gespeichert.
2. **Abdeckung und Lücken (#78):** Lädt das Abrufprotokoll für die 23, 24 oder 25 UTC-Stunden des Berliner Tages (`load_fetchlog`, mit `AFIR_CURSOR_MAX_AGE_MIN` Minuten Rand) und berechnet `alive_minutes` und `gaps`. Dynamische Angebote ohne jeglichen Eintrag im Abrufprotokoll erhalten bei Tageslänge über `AFIR_CURSOR_MAX_AGE_MIN` eine ganztägige Lücke, damit mitgeführter Zustand bis zum nächsten Snapshot ungültig (`valid = False`) wird.
3. **Carry-in:** Liest `state/afir_state/date=<Vortag>/state.parquet`, sofern vorhanden. Fehlt die Datei (erster Tag), läuft der Tag ohne Carry-in; Zustände bis zum ersten Snapshot bleiben `unknown`.
4. **Angebotsweise Verarbeitung (speicherschonend):** Sammelt alle dynamischen Angebote aus Rohdaten des Tages, Carry-in und Abrufprotokoll und verarbeitet sie einzeln. Die dynamischen Stundendateien der UTC-Tage `d - 1` und `d` innerhalb von `[start_utc, end_utc)` werden über `iter_raw` (#70) und `parse_dynamic` (#74) als Strom in Eingangsreihenfolge gelesen (mit `received_at` bei Push-Paketen, sonst `fetched_at`). `build_events` (#77) erzeugt Events und Endstand; die Events jedes Angebots werden direkt als Row-Group in eine Staging-Parquet-Datei geschrieben und anschließend verworfen, sodass nie die Rohdaten oder Events aller Angebote gleichzeitig im Arbeitsspeicher liegen. Danach berechnen `state_minutes` (#79/#80), `daily_prices` (#81) und `merge_daily` (#82) die Tageszeilen des Angebots.
5. **Anreicherung, atomare Ausgabe, Serving-Aggregate und Fortschrittsmarke:** Reichert `afir_sites` vor dem Schreiben über `sites.py` (#86) mit Kreisdaten (`ags`, `kreis`, `bundesland`) und BNetzA-Verknüpfung (`bnetza_ladestation_id`, `bnetza_ladepunkt_id`, `match_method`, `match_distance_m`; bei nicht erreichbarem R2 `None`) an, schreibt der Reihe nach `curated/afir_events/year=YYYY/month=MM/events_YYYY-MM-DD.parquet` (über `.staging/` und `os.replace`), `curated/afir_daily/date=YYYY-MM-DD/daily.parquet` (`write_daily`), `state/afir_state/date=YYYY-MM-DD/state.parquet` (`write_state`) sowie `curated/afir_sites/snapshot_date=YYYY-MM-DD/sites.parquet` (`write_sites`) und `curated/afir_quality/date=YYYY-MM-DD/quality.parquet` (`write_quality`, #89) und rechnet anschließend die vollständigen Serving-Dateien `serving/afir_kreis_day.parquet` und `serving/afir_operator_day.parquet` über `build_serving` (#87) neu. Erst wenn alle Ausgaben erfolgreich geschrieben sind, wird `state/last_built_day` atomar auf `YYYY-MM-DD` fortgeschrieben — jedoch nur lückenlos (`Vortag + 1 Tag` bzw. beim ersten Lauf): Das Nachbauen eines älteren Tages lässt eine neuere Marke stehen, und das Überspringen ungebauter Tage warnt und verschiebt `last_built_day` nicht, damit die Aufbewahrung (#83) keine ungebauten Rohdaten löscht. Zweimaliges Ausführen für denselben Tag ersetzt alle Ausgabedateien vollständig und ändert das Ergebnis nicht.
6. **Zusammenfassung:** Loggt am Ende jedes Tages `INFO` mit Anzahl EVSE, Stammdaten-Ladepunkten (`sites`), Paketen (Snapshots/Deltas), Events, mittlerer Abdeckung und Laufzeit, danach die 5 Angebote mit der schlechtesten Abdeckung aus dem Qualitätsbericht.

## Tagesdienst (`daily_runner.py`)

`daily_runner.py` ist der Dauerdienst auf `hal` (Compose-Dienst `afir-daily`, #88). Er holt verpasste Tage nach, lädt die Serving-Dateien hoch und wendet die Aufbewahrung an. Aufruf über `python -m etl.afir.daily_runner [--data-dir <Pfad>]`. Der Dienst läuft bis `SIGTERM`/`SIGINT` und beendet sich dann sauber (Exit-Code `0`).

| Funktion / Konstante | Zweck |
|---|---|
| `run_once(data_dir, current, *, build_fn, publish_fn, cleanup_fn)` | ein Durchgang: Tage nachholen, einmal hochladen, Aufbewahrung; liefert die in diesem Durchgang aufbereiteten Tage (älteste zuerst). Die drei Funktionen sind austauschbar für Tests |
| `run_loop(data_dir, *, now, wait, stop_event, run_fn)` | ruft `run_once` beim Start und danach täglich zu `RUN_TIME`; Uhr (`now`) und Warten (`wait`) sind austauschbar, standardmäßig wartet `stop_event.wait` und weckt bei einem Beenden-Signal sofort auf |
| `RUN_TIME` | Termin `03:30` Uhr `Europe/Berlin` |
| `main(argv, *, now, wait)` | `--data-dir` hat Vorrang vor `AFIR_DATA_DIR` (Standard `/data`). Ungültige Speichereinstellungen führen zu Exit-Code `2` |

**Ablauf je Durchgang:**

1. **Nachholen.** Der Dienst verarbeitet die Tage von `state/last_built_day` + 1 bis zum gestrigen Berliner Kalendertag in aufsteigender Reihenfolge. Vor jedem `build_day` prüft er den freien Platz auf `AFIR_DATA_DIR` mit demselben Wächter wie der Collector, aber gegen die eigene, niedrigere Grenze `AFIR_DAILY_MIN_FREE_GB` (Standard 5 GiB). Weil die Aufbewahrung nur Rohdaten bereits aufbereiteter Tage löscht, baut der Tagesdienst unterhalb von `AFIR_MIN_FREE_GB` weiter Tage, damit die Aufbewahrung wieder Platz schafft und der Collector weiterschreiben kann. Ist `AFIR_DAILY_MIN_FREE_GB` nicht kleiner als `AFIR_MIN_FREE_GB`, warnt der Dienst beim Start. Zu wenig Platz oder eine fehlgeschlagene Messung führt zu einer `WARNING` und beendet das Nachholen für diesen Durchgang. Upload und Aufbewahrung laufen anschließend.
2. **Fehler an einem Tag:** Ein Fehler (jede Ausnahme) wird mit Traceback geloggt und beendet das Nachholen. Spätere Tage werden nicht versucht, also wird nie ein Tag übersprungen; `state/last_built_day` bleibt auf dem letzten fertigen Tag, und der nächste Termin beginnt wieder mit dem fehlgeschlagenen Tag.
3. **Upload einmal:** `publish_serving(<data_dir>/serving)` läuft genau einmal je Durchgang, nicht je Tag. `build_day` rechnet die Serving-Dateien nach jedem Tag selbst neu, der Dienst rechnet sie nicht noch einmal. Jede Ausnahme (`ValueError` aus der Plausibilitätsprüfung oder wegen leerer Dateien vor dem ersten aufbereiteten Tag, `ConfigError`, `FileNotFoundError`, Fehler von boto) wird nur geloggt; sie hält weder den Dienst noch `state/last_built_day` auf. Weil der Upload bei **jedem** Durchgang läuft, auch ohne neu aufbereiteten Tag, wird ein fehlgeschlagener Upload beim nächsten Termin wiederholt. Ohne `AFIR_R2_BUCKET` überspringt `publish_serving` den Upload ohne Fehler.
4. **Aufbewahrung.** `cleanup_raw(<data_dir>)` (#83) schützt die Rohdaten für aufgeschobene oder fehlgeschlagene Tage anhand von `state/last_built_day`. Mit `AFIR_EVENTS_RETENTION_DAYS` bereinigt der Dienst außerdem die Ereignisse. Fehler protokolliert er pro Aufbewahrungsschritt.

**Regeln:**

- **Erster Start:** Fehlt `state/last_built_day`, wird nur der gestrige Tag aufbereitet, weil der Beginn der Rohdaten unbekannt ist. Ältere Tage vorher mit `python -m etl.afir.build_day --date ... --until ...` nachrechnen. Das ist nicht nur für eine lückenlose Reihe nötig: Setzt der Lauf die Marke auf gestern, darf die Aufbewahrung im selben Durchgang nie aufbereitete Rohdaten löschen, die älter als `AFIR_RAW_RETENTION_DAYS` sind.
- **Beschädigte Marke.** Eine unlesbare oder ungültige `state/last_built_day` führt zu einem Fehler im Log, setzt das Nachholen aus und schützt die Rohdaten. Der Dienst versucht den Upload und prüft konfigurierte Ereignisfristen anhand der Tagesdateien.
- **Termin und Sommerzeit:** Der nächste Termin ist das nächste `03:30` in `Europe/Berlin`; die Wartezeit wird in UTC berechnet und beträgt am Tag der Umstellung 23 bzw. 25 Stunden. `03:30` liegt nie in der Umstellungsstunde. Wacht der Dienst kurz vor dem Termin auf, läuft der Durchgang einfach früher; er ist wiederholbar, weil `build_day` Tage ersetzt statt anzuhängen.
- **Beenden:** Ein Beenden-Signal wirkt zwischen zwei Durchgängen sofort. Mitten im Durchgang ist ein Abbruch (`SIGKILL` nach `stop_grace_period`) unkritisch, weil `build_day` seine Ausgaben atomar schreibt und `state/last_built_day` zuletzt.
- **Konfiguration.** Der Dienst liest `AFIR_DATA_DIR`, `AFIR_CURSOR_MAX_AGE_MIN` (für `build_day`) und `AFIR_R2_*` (#94). Beim Start validiert er `AFIR_MIN_FREE_GB`, `AFIR_DAILY_MIN_FREE_GB`, `AFIR_RAW_RETENTION_DAYS` (#83) und `AFIR_EVENTS_RETENTION_DAYS` (#131).
- Der Dienst prüft beim Start die Lesbarkeit von `VG250_KRS.shp` und den Begleitdateien `.shx`, `.dbf`, `.prj` und `.cpg` am Pfad aus `sites.py`. Bei einem Lesefehler schreibt er `Cannot read district shapefile` als `WARNING` mit dem betroffenen Pfad und startet den Tageslauf.
- **BNetzA-Verknüpfung:** `sites.py` (#86) liest das BNetzA-Register mit den `R2_*`-Variablen (nicht `AFIR_R2_*`). Setzt der Compose-Dienst sie nicht, bleiben die BNetzA-Spalten in `afir_sites` leer (siehe „Kreiszuordnung“).

## Container und Deploy (`deploy/`)

- `deploy/Dockerfile`: baut auf `python:3.13-slim` (ARM64-tauglich für Raspberry Pi 5 / `hal`), installiert die fixierten Laufzeitabhängigkeiten per `uv sync --frozen --no-dev` aus `pyproject.toml`/`uv.lock` und läuft als unprivilegierter Benutzer `afir` (UID 1000).
- `deploy/Dockerfile.dockerignore` begrenzt den Build-Kontext auf `pyproject.toml`, `uv.lock` und den Python-Code unter `etl/` und schließt lokale `.env`-Dateien, Schlüssel und Tests aus.
- `deploy/docker-compose.yml` definiert `afir-collector` (`restart: unless-stopped`) und `afir-receiver` (`restart: always`, nur im internen Netz auf Port `8080`, Healthcheck auf `/health`), beide mit Bind-Mount `${AFIR_HOST_DATA_DIR}:/data`, schreibgeschütztem Secrets-Mount `${AFIR_HOST_SECRETS_DIR}:/secrets:ro`, CPU-/RAM-Limits (`1.0` CPU, `512M` RAM) zum Schutz parallel laufender Dienste wie Pi-hole sowie Log-Rotation (`json-file`, 5 × 10 MB). Der Tagesdienst `afir-daily` (#88, gleiches Image, Befehl `python -m etl.afir.daily_runner`, `restart: unless-stopped`) mountet das Datenverzeichnis und bindet das VG250-Verzeichnis schreibgeschützt ein (#130). Er bekommt `AFIR_MIN_FREE_GB`, `AFIR_DAILY_MIN_FREE_GB`, `AFIR_RAW_RETENTION_DAYS`, `AFIR_EVENTS_RETENTION_DAYS`, `AFIR_CURSOR_MAX_AGE_MIN` und `AFIR_R2_*` aus der `.env` und ist auf `1.0` CPU und `1G` RAM begrenzt (Startwert, wird in #92 geprüft).
- `deploy/.env.example` ist die Vorlage für die Umgebungsvariablen (Host-Pfade, Container-Pfade, `AFIR_BASE_URL`, `AFIR_POLL_SECONDS`, `AFIR_MAX_PACKAGES_PER_DRAIN`, `AFIR_CURSOR_MAX_AGE_MIN`, `AFIR_MIN_FREE_GB`, `AFIR_REQUEST_TIMEOUT_SECONDS`, `AFIR_DAILY_MIN_FREE_GB`, `AFIR_RAW_RETENTION_DAYS`, `AFIR_EVENTS_RETENTION_DAYS`, `AFIR_PUSH_TOKEN`, `AFIR_RECEIVER_PORT` und `AFIR_R2_*`) mit den Vorgaben für den [Übergangsbetrieb auf der microSD](deploy/RUNBOOK.md#übergangsbetrieb-auf-der-microsd).
- [`deploy/RUNBOOK.md`](deploy/RUNBOOK.md): Betriebsanleitung für `hal` (Zertifikat, Einrichtung, Pull-Collector, Push-Empfänger, Tagesdienst, Speicher, Fehlersuche und Backup).
