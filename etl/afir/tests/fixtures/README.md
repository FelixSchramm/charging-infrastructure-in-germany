# AFIR-Testdaten

**Alle Dateien sind synthetisch.** Betreiber, Kennungen, UUIDs, EVSE-IDs, BNetzA-Stationsnummern, Adressen und Preise sind erfunden (E-Mail- und Web-Adressen nur mit `.example`). Koordinaten liegen in Berlin, München, Hamburg und Stuttgart, damit spätere Tests sie einem Kreis zuordnen können, gehören aber zu keiner echten Station. Echte Betreiberpakete kommen nicht ins Repo, das Repo ist öffentlich. Sie bleiben außerhalb des Checkouts auf dem Betriebsrechner (#63). [Feldkatalog](../../docs/afir-enbw-datenfelder-2026-12-01.md) · [Testbericht](../../docs/afir-testbericht-2026-11-30.md) · [Fixture-Issue #65](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/65)

## Herkunft der Struktur

Die Struktur stammt aus den offiziellen Beispielen des Mobilithek-Profils, Version 01-00-00, Revision 2: [MobilithekDE/AFIR-DATEX-II-Recharging-Profil](https://github.com/MobilithekDE/AFIR-DATEX-II-Recharging-Profil), `Releases/Version 01-00-00/Schema und Beispiele/EnergyInfrastructure{Table,Status}Publication/*_rev2.json`. Inhalte sind ersetzt, Feldnamen und Schachtelung bleiben. Alle Dateien wurden einmalig gegen die JSON-Schemas dieses Profils geprüft und sind schemakonform. Das gilt auch für die beobachteten Abweichungen unten, denn das Schema erlaubt `occupied` und beide Ladepunkt-Statusobjekte.

Statische Dateien haben die Wurzel `payload.aegiEnergyInfrastructureTablePublication` ohne Message-Container. Dynamische Dateien liegen regulär im `messageContainer` mit `exchangeInformation`; einzelne Anbieter (z. B. GP JOULE Connect, siehe `dyn_gpjoule_like.json`) liefern die Statuspublikation ohne `messageContainer` direkt unter `payload`.

## Dateien

### Profilkonform

| Datei | Inhalt |
|---|---|
| `stat_small.json` | 2 Standorte, 3 Stationen, 4 Ladepunkte. Je Ladepunkt `idG`/`versionG`, `externalIdentifier` mit `evseId`, Stecker, `maxPowerAtSocket` (W) und ein Ad-hoc-Tarif (`energyRate` mit `idG`, `ratePolicy = adHoc`, `pricePerKWh`). Je Station `stationIdBNetzA`, Koordinaten und Betreiber-IDs. **Lücken mit Absicht:** der dritte Ladepunkt hat **keine** `evseId` (seine `idG` ist eine UUID), die dritte Station hat **keine** Koordinaten (nur der Standort hat welche). |
| `stat_small.json.gz` | gzip-Variante, entpackt byteidentisch. |
| `dyn_snapshot.json` | Snapshot (`codedExchangeProtocol = snapshotPull`) für alle 4 Ladepunkte, Verweis über `reference.idG`: `available`, `charging`, `outOfOrder`, `unknown`. Ein `energyRateUpdate` am zweiten Ladepunkt (0,57 statt 0,55 aus den Stammdaten). Dieser Ladepunkt trägt außerdem `currentChargingPower`, `remainingChargingTime` und ein `plannedRefillPointStatus` mit `reserved`. Das ist **kein** aktueller Status, ein Parser darf nur `status.value` lesen. |
| `dyn_snapshot.json.gz` | gzip-Variante, entpackt byteidentisch. |
| `dyn_sequence/` | Ablauf in Ankunftsreihenfolge, die Nummer im Dateinamen gibt sie vor (nicht nach `publicationTime` sortieren). |
| `dyn_sequence/00_snapshot.json` | Anfangszustand, identisch zu `dyn_snapshot.json`. |
| `dyn_sequence/01_delta.json` | Ladepunkt 1 `available` → `charging` (23:40:08), Ladepunkt 4 `unknown` → `available`. |
| `dyn_sequence/02_delta.json` | Ladepunkt 4 `charging` (23:44:00). Gleiche `publicationTime` wie `03_delta.json`. |
| `dyn_sequence/03_delta.json` | Ladepunkt 4 `available` (23:44:20): `charging` dauerte 20 s, also unter 30 s. |
| `dyn_sequence/04_delta.json` | Reine Preisänderung: Ladepunkt 2 meldet `charging` mit unverändertem Zeitstempel und einen `energyRateUpdate` (0,57 → 0,62). |
| `dyn_sequence/05_delta.json` | Veröffentlicht nach Mitternacht Europe/Berlin (00:00:12). Ladepunkt 1 `charging` → `available` (00:00:05, die Sitzung reicht über die Tagesgrenze), Ladepunkt 4 `reserved` (23:59:58). Beide Zeiten liegen in UTC am selben Tag, in Berlin an zwei Tagen. |

Alle Zeiten der Reihe haben den Offset `+01:00` (kein Sommerzeit-Fall). Den Zeitpunkt eines Zustands gibt `lastUpdated` am Ladepunkt an, nicht `publicationTime`. Jedes Delta enthält nur die geänderten Ladepunkte, jeweils mit Standort und Station darüber.

### Beobachtete Abweichungen vom Profil

Je ein statisches und ein dynamisches Paket im Stil der Live-Befunde vom 30.11./01.12.2026 (Testbericht, Feldkatalog). Die Namen sind „-like“, weil die Inhalte erfunden sind.

| Datei | Abweichung |
|---|---|
| `stat_tesla_like.json` | `modelBaseVersionG = "3.6"`, `profileVersionG = "01-00-00G"`. **Kein** `externalIdentifier` am Ladepunkt: die EVSE-ID steht in `idG` (`DE*SYT*E0P16X1`). **Kein** `stationIdBNetzA`. Der Tarif hängt an der **Station** (`electricEnergy`), nicht am Ladepunkt, mit zeitabhängigem kWh-Preis (0,31 € von 00 bis 04 Uhr, sonst 0,51 €) über `overallPeriod`/`validPeriod`. |
| `dyn_tesla_like.json` | Snapshot mit Zeitstempeln in UTC (`Z`), `reference.idG` ist die EVSE-ID. Status `occupied` statt `charging`, dazu `available` und `unknown`. |
| `stat_enbw_like.json` | EVSE-ID in `idG`. Die numerische BNetzA-Kennung steht in `station.externalIdentifier[]` unter dem Typ `operatorIdBNetzA`, am Betreiberobjekt dagegen der Kurzcode. Preise netto (`taxIncluded = false`, `taxRate = 19`), `pricePerMinute` mit `timeBasedApplicability` (`fromMinute`/`toMinute = 0`). `energyRate.idG = "adHoc"` bei **allen** Tarifen, also nicht eindeutig. Der Ladepunkt mit zwei Steckern hat zwei gleiche Tarifeinträge. Profilname `Afir Energy Infrastructure`. |
| `dyn_enbw_like.json` | `deltaPull`, `reference.idG` ist die EVSE-ID, das Statusobjekt heißt `aegiRefillPointStatus` (das Profilbeispiel nutzt `aegiElectricChargingPointStatus`). Ein Ladepunkt wechselt auf `charging`, der andere wiederholt Status und Zeitstempel unverändert. |
| `dyn_gpjoule_like.json` | **Kein** `messageContainer`, oberste Ebene ist direkt `payload` mit `modelBaseVersionG`, `profileNameG`, `profileVersionG` und `aegiEnergyInfrastructureStatusPublication` (wie am 02./04.12.2026 bei GP JOULE Connect beobachtet, #132). Enthält alle 4 Ladepunkte aus `stat_small.json` (`aegiElectricChargingPointStatus`, 2 Standorte, 3 Stationen) als Gesamtabbild ohne `codedExchangeProtocol`. |
| `stat_gls_like.json` | 1 Standort, 1 Station ohne `externalIdentifier` (also ohne `stationIdBNetzA`), 5 Ladepunkte mit UUID-`idG` nach dem GLS-Mobility-Befund vom 02./04.12.2026 (#133): zwei gültige EVSE-IDs in `externalIdentifier` **ohne** `typeOfIdentifier` (ohne `*` als `DESYGE0000001` und kleingeschrieben mit `*` als `de*syg*e0000002`), ein regulärer Eintrag mit `typeOfIdentifier = evseId`, ein ungültiger Eintrag ohne `typeOfIdentifier` (`NOT-AN-EVSE-ID`) und ein EVSE-ähnlicher Eintrag mit anderem `typeOfIdentifier` (`stationIdBNetzA`), der nicht als EVSE-ID übernommen werden darf. |
| `stat_eclearing_like.json` | 1 Standort, 1 Station in Deutschland (`countryCode = DE`, aber ausländischer `publicationCreator.country = NL` wie bei einem internationalen Hub), 2 Ladepunkte nach dem e-clearing.net-Befund vom 02./04.12.2026 (#134): alle `energyPrice`-Einträge tragen `taxIncluded = false` **ohne** `taxRate`, abgedeckt sind `pricePerKWh`, `pricePerMinute`, `flatRate` sowie übersprungene Preisarten (`other` und `parkingFee`). |

### Sonderpakete

| Datei | Inhalt |
|---|---|
| `push_test_request.json` | Paket, das „Verbindung testen“ im Mobilithek-Portal per Push schickt (beobachtet am 09.12.2026, #150): alle Werte lauten `testRequest`, `publicationTime` ist `2017-11-16T11:04:00Z`, es gibt keinen `messageContainer` und kein `codedExchangeProtocol`. Der Empfänger quittiert es, speichert es aber nicht; `parse_dynamic` überspringt es. Der Inhalt von `exchangeInformation` ist angenommen. |

## Was bewusst fehlt

Nur das, was für Status, Zuordnung und Preise nötig ist, ist abgebildet. Es fehlen: Helpdesk, Stellplatzgruppen, Ausstattung (`amenities`, `supplementalFacility`), `mobilityServiceProvider`, `roamingPlatform`, `energyDistributor`, Einfahrten (`entrance`), Polygone, Fotos, Öffnungszeiten mit Zeitplan (alle Standorte und Stationen sind durchgehend offen), Ausnahmezeiträume, Spannungen, Smart-Charging-Angaben und Zahlungsarten (außer bei `stat_enbw_like.json`). Ebenso fehlen Zählerstände, geladene kWh und Sitzungs-IDs, die laut Feldkatalog auch live nicht vorkommen. HTTP-Kopfzeilen (`ETag`, `Last-Modified`) sind kein Teil der Dateien. Collector-Tests legen sie in ihren Mocks an.

## Angenommene und unsichere Werte

- **`codedExchangeProtocol`:** `snapshotPull` und `deltaPull` sind live bei Tesla und EnBW beobachtet und stehen in allen dynamischen Dateien. Das Profilbeispiel nutzt `snapshotPush`. Für Push (#96) wären `snapshotPush` und `deltaPush` zu erwarten, sie sind hier **nicht** abgebildet und bis zum ersten echten Push-Paket unbestätigt.
- **Zeitfenster der Preise:** `startTimeOfPeriod`/`endTimeOfPeriod` stehen mit Offset `+01:00`. Ob die Anbieter lokale Zeit oder UTC meinen (das Profilbeispiel schreibt `Z`), ist offen.
- **Bedeutung von `toMinute = 0`** bei EnBW ist offen (siehe Feldkatalog), die Fixture übernimmt den Wert.
- **Schreibweise des Profilnamens** (`Afir …` oder `AFIR …`) unterscheidet sich zwischen den EnBW-Angeboten. Welche Datei welche trägt, hält der Feldkatalog nicht fest. Angenommen: statisch `Afir`, dynamisch `AFIR`. Parser dürfen den Namen nicht vergleichen.
- **`aegiRefillPointStatus`:** Name des Statusobjekts bei EnBW laut Feldkatalog. Tesla ist dafür nicht belegt, die Tesla-Datei nutzt das Profilobjekt.
- Nummern wie `9900001` als `stationIdBNetzA` sind frei erfunden und können zufällig im echten Register vorkommen. Verknüpfungstests (#86) dürfen sie nur gegen eine eigene Test-Registerdatei prüfen.
