# AFIR-Anbindung: nächste Schritte nach Eingang des Maschinenzertifikats

> **Status (2026-11-30): offen.** Ergänzt das Epic #60 und die manuellen Issues
> #61 (Zugang) und #63 (echte Testdaten). Kein Parallelplan: die Umsetzung bleibt
> in den Relay-Issues #64 bis #90. Dieser Plan hält fest, was heute erledigt und
> recherchiert wurde, und welche Korrekturen an den Issues daraus folgen.

## Erledigt am 30.11.2026
- Maschinenzertifikat (`certificate.p12`, 6078 Bytes) aus der Mobilithek-Mail
  geholt und auf hal unter `~/docker/afir/secrets/certificate.p12` abgelegt
  (Ordner `700`, Datei `600`). **Nicht im Repo**, das Repo ist öffentlich.
- Offizielles AFIR-Profil der Mobilithek gesichtet
  (https://github.com/MobilithekDE/AFIR-DATEX-II-Recharging-Profil, Version
  01-00-00, Doku-Revision 2 vom 10.04.2026) sowie die Technische
  Schnittstellenbeschreibung der Mobilithek, Version 1.3.2 vom 07.11.2025.

## Erkenntnisse aus der Recherche

### 1. Struktur der Daten (DATEX II v3, Profil „AFIR Energy Infrastructure“)
Hierarchie in beiden Publikationen: **Site** (Ladehub) → **Station** →
**RefillPoint / ElectricChargingPoint** (Ladepunkt, EVSE).

Statisch (`aegiEnergyInfrastructureTablePublication`), Pfad je Ladepunkt:
`energyInfrastructureTable[].energyInfrastructureSite[].energyInfrastructureStation[].refillPoint[].aegiElectricChargingPoint`

| Feld | Pfad (relativ) |
|---|---|
| interne ID Site / Station / Ladepunkt | jeweils `idG` (UUID) plus `versionG` |
| EVSE-ID | Ladepunkt `externalIdentifier[]` mit `typeOfIdentifier.extendedValueG == "evseId"` |
| **BNetzA-Ladestations-ID** | Station `externalIdentifier[]` mit `extendedValueG == "stationIdBNetzA"` |
| Betreiber-ID | `operator.afacAnOrganisation.externalIdentifier[]` mit `extendedValueG == "operatorId"` |
| Koordinaten | `locationReference.locPointLocation.coordinatesForDisplay.latitude/longitude` (Station), Site analog unter `locAreaLocation` |
| PLZ | `...locLocationExtensionG.FacilityLocation.address.postcode` |
| Stecker / Leistung | `connector[].connectorType.value`, `connector[].maxPowerAtSocket` (Watt) |
| Ad-hoc-Preis | `electricEnergy[].energyRate[]` mit `ratePolicy.value == "adHoc"`, darin `energyPrice[].priceType.value` und `value`, Währung `applicableCurrency[]` |

Dynamisch (`aegiEnergyInfrastructureStatusPublication`, im `messageContainer`):
`energyInfrastructureSiteStatus[].energyInfrastructureStationStatus[].refillPointStatus[].aegiElectricChargingPointStatus`
mit `reference.idG` (verweist auf die **UUID** des Ladepunkts aus der statischen
Publikation, nicht auf die EVSE-ID), `lastUpdated`, `status.value`,
`energyRateUpdate[].energyPrice[]` (Preisänderung, verweist per
`energyRateReference.idG` auf die Rate aus der Stammdatei).

Folgen:
- **Die dynamischen Daten sind ohne die statischen nicht auswertbar.** Die
  EVSE-ID kommt nur über die UUID-Zuordnung aus der statischen Publikation.
  Der Parser für dynamische Pakete (#74) braucht deshalb eine Lookup-Tabelle
  `idG → evse_id` aus #75, oder `evse_id` wird erst in #77 ergänzt.
- **`stationIdBNetzA` erlaubt den Join mit dem Ladesäulenregister**, also mit dem
  bestehenden Dashboard-Parquet. Das ist ein großer Vorteil gegenüber OBELIS.
  Wie gut die Betreiber das Feld füllen, muss mit echten Daten geprüft werden.
- Preistypen (`PriceTypeEnum`): `pricePerKWh`, `pricePerMinute`, `basePrice`,
  `flatRate`, `free`, `other`, `extendedG`. Abbildung auf `price_kwh`,
  `price_minute`, `price_session` (= `basePrice`/`flatRate`) in #74/#81.

### 2. Statuswerte und Abbildung auf vier Klassen (#76)
Zulässig laut Schema: `available`, `blocked`, `charging`, `faulted`,
`inoperative`, `occupied`, `outOfOrder`, `outOfStock`, `planned`, `removed`,
`reserved`, `unavailable`, `unknown`, `extendedG`.
Das Profil sagt: im Normalbetrieb wechseln nur `available`, `charging` und evtl.
`reserved`; `occupied` und `outOfStock` sollen nicht benutzt werden.

Vorschlag:
| Klasse | Werte |
|---|---|
| `occupied` | `charging`, `occupied`, `reserved`, `blocked` |
| `available` | `available` |
| `out_of_order` | `faulted`, `outOfOrder`, `unavailable`, `outOfStock`, `inoperative` |
| `unknown` | `unknown`, `extendedG`, alles Unbekannte |
| ausschließen (nicht in Betrieb) | `planned`, `removed` |

`blocked` (Fahrzeug blockiert ohne zu laden) zählt als belegt, aber **nicht** als
Belegung im Sinne von `occupancy_count`; dafür nur `charging`. Das in #80
entscheiden.

### 3. Abruf: Deltas und Paketpuffer, wichtigste Korrektur am Epic
- Dynamische Angebote sind **Delta-Publikationen**: ein Gesamtabbild
  (Snapshot) spätestens alle 3.500 Deltas oder 6 Stunden, dazwischen nur
  Änderungen einzelner Ladepunkte, bis zu 1 Paket pro Sekunde.
- Die Mobilithek legt die Pakete in einem Puffer ab (neuer Snapshot leert ihn).
  **Ein Pull liefert genau ein Paket**: ohne `If-Modified-Since` das neueste, mit
  dem Header das nächste nach dem Zeitstempel. Initialisierung: erster Request mit
  einem Zeitstempel weit in der Vergangenheit, das liefert den Snapshot; danach
  mit dem jeweiligen `Last-Modified` weiter, bis 304 kommt.
- Konsequenz für #68/#72: **Ein Abruf pro Minute und Abo reicht nicht.** Der
  Collector muss je Abo in einer Schleife ziehen, bis 304 kommt, sonst gehen
  Deltas verloren. Bei vielen Abos und bis zu 60 Paketen pro Minute auf das
  Limit achten („maximale Anzahl an Zugriffen überschritten“ → 404).
- `Last-Modified` hat nur Sekundenauflösung (aufgerundet). Mehrere Deltas in
  derselben Sekunde könnten übersprungen werden. Das Profil (Rev2) schreibt,
  dass die Mobilithek inzwischen **ETag** unterstützt und dass das für Deltas
  besser geeignet ist; die Schnittstellenbeschreibung 1.3.2 erwähnt ETag noch
  nicht. → Beim ersten Live-Test prüfen, ob die Antwort einen `ETag`-Header hat
  und ob `If-None-Match` funktioniert.
- Endpunkt laut Schnittstellenbeschreibung 1.3.2, Kapitel 7.2.3.2.1:
  `https://mobilithek.info:8443/mobilithek/api/v1.0/subscription/datexv3?subscriptionID=<id>`.
  Das Epic nennt `.../api/V1.0/subscription?subscriptionID=<id>`. Beide beim
  ersten Test ausprobieren und das Ergebnis in #68 nachtragen.
- Pakete verfallen nach der Gültigkeitsdauer des Angebots: längere Ausfälle von
  hal lassen sich nicht nachholen, nach einem Neustart neu initialisieren (Snapshot).

## Nächste Schritte

> **Update 30.11.2026 abends:** A1 und A2 erledigt (Zertifikat gültig bis
> 29.11.2028, PEM-Dateien liegen in `~/docker/afir/secrets/`). Endpunkt getestet:
> nur `.../v1.0/subscription/datexv3?subscriptionID=` ist die API, die Variante aus
> dem Epic liefert HTML. Ergebnisse und Bewertung des Epics:
> `04_documents/afir-testbericht-2026-11-30.md`. Offen ist A3 (Abos).

### A. Manuell (Felix)
1. Passwort aus der SMS lokal hinterlegen, z. B. in `~/docker/afir/secrets/.env`
   als `MOBILITHEK_CERT_PASSWORD` (`chmod 600`).
2. Zertifikat in PEM umwandeln und Ablaufdatum notieren (#61):
   ```bash
   cd ~/docker/afir/secrets
   openssl pkcs12 -in certificate.p12 -clcerts -nokeys -out client.crt.pem
   openssl pkcs12 -in certificate.p12 -nocerts -nodes -out client.key.pem
   chmod 600 client.*.pem
   openssl x509 -in client.crt.pem -noout -subject -issuer -enddate
   ```
   Bei einem Fehler wie „unsupported algorithm RC2-40-CBC“ zusätzlich `-legacy`
   angeben.
3. In der Mobilithek die Rolle „Bestellmanagement“ setzen, nach
   `AFIR-recharging` suchen und zunächst **3 bis 5 große Betreiber**
   abonnieren, jeweils `stat` und `dyn`. Die Subskriptions-IDs notieren.

### B. Erster Live-Test (gemeinsam, sobald A erledigt)
```bash
cd ~/docker/afir/secrets
curl -sS -D - -o /tmp/afir_stat.json.gz \
  --cert client.crt.pem --key client.key.pem \
  -H 'Accept-Encoding: gzip' \
  'https://mobilithek.info:8443/mobilithek/api/v1.0/subscription/datexv3?subscriptionID=<STAT_ID>'
```
Prüfen und in #61/#68 notieren:
- [ ] Welcher Endpunkt funktioniert (`/datexv3?` oder `?subscriptionID=` direkt)
- [ ] Header `Last-Modified` und `ETag` vorhanden? Funktioniert `If-None-Match`?
- [ ] JSON oder XML (`Content-Type`), Größe des statischen Pakets
- [ ] Dynamisch: `codedExchangeProtocol` im `messageContainer` (Snapshot oder Delta),
      wie viele Pakete pro Minute bis zum ersten 304
- [ ] Ist `stationIdBNetzA` gefüllt, und trifft es IDs im BNetzA-Register?
- [ ] Danach Pakete gekürzt als echte Fixtures sichern (#63)

### C. Anpassungen an den Issues

> **Erledigt am 30.11.2026:** Epic #60 und alle Unter-Issues nach dem Testbericht
> umgebaut, neues Issue #94 (Upload der Serving-Dateien nach R2). Reihenfolge jetzt
> #75 vor #74 und #78 vor #77. Die Punkte unten sind darin enthalten; Ergebnisse aus
> dem Live-Test (#63) werden dort nachgetragen.
- #68: Endpunkt korrigieren, Abruf als Schleife „bis 304“ beschreiben,
  ETag-Variante aufnehmen, falls verfügbar.
- #69: statt nur `Last-Modified` den Zeiger (`Last-Modified` bzw. `ETag`) je Abo
  speichern; nach Neustart oder 404 neu initialisieren.
- #72: Schleife je Abo bis 304 statt eines Abrufs pro Minute; Zugriffslimit beachten.
- #65: die offiziellen Beispiele aus dem Mobilithek-Profil
  (`EnergyInfrastructure*Publication_rev2.json`) als Vorlage für die synthetischen
  Fixtures nehmen.
- #74/#75/#77: Zuordnung `idG → evse_id` über die statische Publikation;
  `stationIdBNetzA` als Spalte in `parse_static` aufnehmen.
- #76: Abbildungstabelle aus Abschnitt 2 übernehmen.

## Quellen
- Mobilithek AFIR-DATEX-II-Recharging-Profil, Version 01-00-00, Rev2:
  https://github.com/MobilithekDE/AFIR-DATEX-II-Recharging-Profil
  (Kapitel 2.2 Delta-Publikation, 2.3 Zustandsänderungen; Schemas und Beispiele)
- Mobilithek Technische Schnittstellenbeschreibung 1.3.2 (07.11.2025), Kapitel 4.3,
  4.4, 4.8 und 7.2.3.2.1: https://mobilithek.info/cms/downloads/tssb-de
