# EnBW mobility+ · Stammdaten und dynamische AFIR-Daten

Live-Test am **1. Dezember 2026, 00:12–00:16 Uhr MEZ**. Das statische Angebot beschreibt 2.451 Standorte mit 5.442 Stationen und 11.780 Ladepunkten. Das dynamische Angebot liefert einen vollständigen Status-Snapshot und danach Pakete mit Aktualisierungen. Über die Ladepunkt-ID ließen sich alle 11.780 Snapshot-Einträge mit den Stammdaten verbinden.

Für den Feldkatalog wurden das vollständige statische Paket, der dynamische Snapshot und die folgenden 29 Deltas ausgewertet. Für weitere 20 Deltas ab dem damals neuesten Paket wurden die Transport- und Publikationszeiten protokolliert. Alle Häufigkeiten und Preise beziehen sich auf diese Stichprobe. [Statisches Angebot der EnBW AG](https://mobilithek.info/offers/907574882292453376) · [Dynamisches Angebot der EnBW AG](https://mobilithek.info/offers/907575401287241728) · [Epic #60](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/60)

## Stammdaten

Ein **Standort** bündelt Stationen an einem Ort. Eine **Station** hat einen oder mehrere Ladepunkte. Ein **Ladepunkt** hat eine eigene EVSE-ID und kann mehrere Anschlüsse haben. Im Paket stehen daher 12.444 Anschlüsse für 11.780 Ladepunkte.

| Ebene | Welche Angaben EnBW liefert | Befund im Paket |
|---|---|---|
| Publikation und Tabelle | Sprache, Publikationszeit, Herausgeber mit Land und nationaler Kennung, DATEX- und Profilversionen, Tabellen-ID und -version | Deutsch, Herausgeber `DE-NAP-EnBWAG`, Profilversion `01-00-00`, Tabellen-Version `2`. Publiziert am 30.11. um 01:04:53 MEZ. |
| Standort · Identität und Lage | Standort-ID und -version, Zusatztext, Breitengrad, Längengrad, Land, PLZ, Ort, Straße und gegebenenfalls Hausnummer | Alle 2.451 mit Koordinaten und Straße, 2.343 mit Hausnummer. Der Zusatztext lautet durchgehend „EnBW-Ladestation“. |
| Standort · Betrieb und Zugang | Betreibername und -kennungen, Helpdesk mit Name und Telefonnummer, Öffnungszeiten, Kennzeichnung der Barrierefreiheit | 2.130 Standorte als durchgehend geöffnet, 321 mit Zeitplan. Bei 70 ist `barrierFreeAccessible` gesetzt. Ein leeres Feld lässt die Barrierefreiheit offen. |
| Station · Identität und Lage | Stations-ID und -version, externe Kennung, Betreiber, eigene Punktkoordinaten, Adresse, Zeitzone, NUTS-1-Gebiet | 5.442 Stationen mit Koordinaten, PLZ, Straße und `Europe/Berlin`, 5.198 mit Hausnummer. 5.433 tragen eine externe Kennung direkt an der Station. |
| Station · Betrieb und Nutzung | Öffnungszeiten, Barrierefreiheit, maximale Gesamtleistung, Zahl der Ladepunkte, Authentifizierungsarten, Sprachen am Terminal und Bedienungsart | 4.697 durchgehend geöffnet, 745 mit Zeitplan. 22–480 kW Gesamtleistung, 1–10 Ladepunkte je Station, Deutsch und Englisch, durchgehend Selbstbedienung (`unattended`). Als Authentifizierung kommen `overTheAir`, MIFARE Classic/Desfire, Kreditkarte, Debitkarte und vereinzelt `unlimitedAccess` vor. |
| Station · Stellplätze und Ausstattung | Stellplatzgruppe mit eigener ID und Version, Anzahl, Beleuchtung, Überdachung, Barrierefreiheit, Fahrzeug- und Antriebsart, EU-Fahrzeugklassen, Höhenbeschränkung, Zusatzausstattung | 206 Stationen und zugehörige Stellplatzgruppen sind als barrierefrei markiert. 636 Stellplatzgruppen sind als beleuchtet und überdacht gemeldet. 597 enthalten die Höhenbedingung „unter 3,5 m“. 122 Stationen melden eine Toilette. |
| Ladepunkt · Identität und elektrische Daten | EVSE-ID in `idG`, Version, Abgabeeinheit, AC/DC, verfügbare Spannungen und Ladeleistungen, Anzahl und Typ der Anschlüsse, maximale Leistung je Anschluss | 9.970 DC- und 1.810 AC-Ladepunkte. 11.116 mit einem und 664 mit zwei Anschlüssen. Leistung je Anschluss 3,7–480 kW. Steckertypen im Feed sind `iec62196T2COMBO` (9.597), `iec62196T2` (1.809), `domesticF` (665) und `chademo` (373). |
| Ladepunkt · Energie und Tarif | Ökostromkennzeichen, Tarifkennung, Tarifart, letzte Tarifaktualisierung, Währung, Zahlverfahren, Preisbestandteile, Steuer und zeitliche Anwendung | Alle 11.780 Ladepunkte mit Ad-hoc-Tarif in EUR. Alle Energieeinträge sind als Ökostrom gekennzeichnet. Zahlverfahren sind `nfc` und `website`. |

### Was der Preis bedeutet

EnBW liefert zwei Bestandteile je Tarifeintrag. Der kWh-Preis (`pricePerKWh`) gilt für die Energie. Der Minutenpreis (`pricePerMinute`) hat zusätzlich ein Zeitfenster. Beide Beträge sind im Paket als **netto** gekennzeichnet (`taxIncluded = false`, `taxRate = 19`). Die Bruttowerte unten sind aus den Rohwerten berechnet und auf Cent gerundet.

| Ladepunkte | Energiepreis netto → brutto | Minutenpreis netto → brutto | Zeitangabe am Minutenpreis |
|---|---|---|---|
| DC | 0,66386555 → **0,79 €/kWh** | 0,20168067… → **0,24 €/min** | `fromMinute = 30`, `toMinute = 0` |
| AC | 0,58823529 → **0,70 €/kWh** | 0,100840336… → **0,12 €/min** | `fromMinute = 120`, `toMinute = 0` |

Die Bedeutung des Endwerts `toMinute = 0` bleibt anhand der Pakete offen. Die 664 Ladepunkte mit zwei Anschlüssen enthalten jeweils zwei gleich bepreiste Tarifeinträge. `energyRate.idG` lautet in allen 12.444 Einträgen `adHoc`. Eine Zuordnung über diese Tarifkennung allein wäre mehrdeutig.

### Welche Kennung ins Ladesäulenregister führt

EnBW verwendet `operatorIdBNetzA` an zwei Stellen. Im **Betreiberobjekt** steht als Wert `ENB`, daneben die weitere Betreiberkennung `EBW` vom Typ `operatorId`. Direkt im **Stationsobjekt** steht unter `operatorIdBNetzA` eine numerische Zeichenfolge. Von 5.442 Stationen haben 5.433 diesen Eintrag mit insgesamt 5.429 verschiedenen Werten. Bei **5.373 Stationen** trifft der Wert exakt auf eine `ladestation_id` mit Betreiber EnBW im lokalen Register. 60 vorhandene Werte blieben ohne Treffer, neun Stationen ohne Wert. Der Vergleich prüft die Stationsebene. Die Zuordnung der einzelnen Anschlüsse und Ladepunkte innerhalb einer Station ist eine eigene Aufgabe. [Verwendeter Registerstand im Repo](https://github.com/FelixSchramm/charging-infrastructure-in-germany/tree/2439ff7/02_data/03_computed_data)

## Dynamische Daten

| Ebene | Welche Angaben EnBW liefert | Bedeutung für die Auswertung |
|---|---|---|
| Austausch | Protokoll `snapshotPull` oder `deltaPull`, Austauschversion `3.6`, Lieferant `EnBW`, Austauschstatus `online`, Erzeugungszeit der Nachricht | Kennzeichnet Vollstand oder Aktualisierung. `online` beschreibt den Datenaustausch. |
| Publikation | Modell- und Profilversionen, Sprache, Herausgeber, Publikationszeit und Verweis auf die statische Tabelle mit Zielklasse, ID und Version | Verbindet das Paket mit der passenden Stammdatentabelle. |
| Standort | Referenz mit `targetClass`, `idG`, `versionG`, eigener Zeitstempel `lastUpdated`, Liste der Stationsmeldungen | Gruppiert Meldungen eines Standorts. |
| Station | Referenz mit Zielklasse, ID und Version, Liste der Ladepunktmeldungen | Stellt die Verbindung zwischen Standort und Ladepunkt her. |
| Ladepunkt | `aegiRefillPointStatus.reference` mit Zielklasse, ID und Version, `lastUpdated` und `status.value` | `reference.idG` entspricht der EVSE-ID im statischen Ladepunkt. `lastUpdated` datiert den gemeldeten Zustand. |

**Snapshot.** Stand 30.11.2026 um 01:06:21 MEZ waren 10.760 Ladepunkte als `available` (frei), 232 als `charging` (lädt) und 788 als `outOfOrder` (außer Betrieb) gemeldet. Das ergibt genau die 11.780 eindeutigen EVSE-IDs aus den Stammdaten.

**Deltas.** Die nächsten 29 Pakete enthielten je 2–20 Ladepunkteinträge, insgesamt 162 Meldungen für 108 verschiedene EVSE-IDs. Beim Fortschreiben ab dem Snapshot änderte sich **29-mal der Status**. Einmal änderte sich allein der Zeitstempel, 132-mal wiederholten sich Status und Zeitstempel. Bei `DE*EBW*E915110*2` war der letzte bekannte Status beispielsweise `available`. Ein Delta meldete für den 30.11. um 01:06:50 MEZ den Wechsel zu `charging`.

Die untersuchten dynamischen Pakete enthalten Status und Zeitbezug. Preisänderungen, Zählerstände, geladene kWh, tatsächlich abgerechnete Beträge und Sitzungs-IDs kamen darin nicht vor. Belegungsdauer und Auslastung lassen sich erst aus der zeitlichen Folge pro EVSE-ID ableiten. Adressen, Steckerleistung und Tarif kann der Parser über diese ID aus den Stammdaten ergänzen.

### Wie aktuell waren die Meldungen?

Der Abruf ab dem ältesten verfügbaren Paket lieferte den Snapshot vom Vortag und danach 29 unterschiedliche Deltas. Beim statischen Abo lieferte der bedingte Folgeabruf HTTP 304. ETag und `Last-Modified` waren bei beiden Abos vorhanden. Mehrere unterschiedliche Deltas teilten sich dieselbe `Last-Modified`-Sekunde und hatten unterschiedliche ETags.

Ein zweiter dynamischer Test begann beim neuesten verfügbaren Paket. Vom Empfang des ersten bis zum Empfang des zwanzigsten Pakets vergingen **42 Sekunden**. Die ETag-Zeitstempel rückten dabei um **3,754 Sekunden** vor. Alle 20 Antworten waren HTTP 200 mit `deltaPull`. Die `publicationTime` lag um **19:05 Uhr am Vortag**, obwohl der Testclient die Pakete gegen **00:15 Uhr** empfing. Für die spätere Qualitätsmessung sind daher die Zustandszeit am Ladepunkt, die Publikationszeit des Anbieters und die Empfangszeit beim Abruf getrennt zu erfassen. Die ETags beschreiben den Fortschritt im Mobilithek-Puffer. Der Test belegt den Rückstand während dieser Messung, seine Ursache und sein Tagesverlauf sind offen.

## Feldpfade für den Parser

Die statische Wurzel ist `payload.aegiEnergyInfrastructureTablePublication`. Darunter liegt `energyInfrastructureTable[].energyInfrastructureSite[].energyInfrastructureStation[].refillPoint[].aegiElectricChargingPoint`. Dynamisch liegt die Publikation unter `messageContainer.payload[].aegiEnergyInfrastructureStatusPublication`. Der Ladepunktpfad lautet dort `energyInfrastructureSiteStatus[].energyInfrastructureStationStatus[].refillPointStatus[].aegiRefillPointStatus`. Die Schreibweise `[]` markiert eine Liste.

| Ausgangsobjekt | Felder und Unterobjekte |
|---|---|
| Payload beider Angebote | `versionG`, `modelBaseVersionG`, `profileNameG`, `profileVersionG`. Die Profilnamen unterscheiden sich in der Großschreibung (`Afir Energy Infrastructure` bzw. `AFIR Energy Infrastructure`). |
| Publikation beider Angebote | `lang`, `publicationTime`, `publicationCreator.country`, `publicationCreator.nationalIdentifier`. Dynamisch zusätzlich `tableReference[]` mit `targetClass`, `idG`, `versionG`. |
| Statische Tabelle, Standort, Station, Ladepunkt | Jeweils `idG` und `versionG`. Zusatztext am Standort unter `additionalInformation[].values[]`. Mehrsprachige Textwerte führen jeweils `lang` und `value`. |
| Standort und Station · Lage | Koordinaten unter `locationReference.locAreaLocation.coordinatesForDisplay` (Standort) bzw. `locationReference.locPointLocation.coordinatesForDisplay` (Station), jeweils `latitude` und `longitude`. Die Adresse liegt auf **beiden** Ebenen unter `locationReference.locPointLocation.locLocationExtensionG.FacilityLocation.address` mit `postcode`, `city.values[]`, `countryCode`, `addressLine[]` (jeweils `order`, `type.value`, `text.values[]`). An der Station stehen neben `address` auch `timeZone` und `nutsArea[]` mit `nutsCodeType.value` und `nutsCode`. |
| Standort und Station · Betrieb | `operator.afacAnOrganisation.name.values[]` und `externalIdentifier[]` im selben Betreiberobjekt. Kennungen haben `identifier`, `typeOfIdentifier.value`, `typeOfIdentifier.extendedValueG`. Die externe Stationskennung steht direkt in `station.externalIdentifier[]`. Am Standort trägt `helpdesk.afacReferenceableOrganisation` die Felder `idG`, `versionG`, `name.values[]` und `organisationUnit[].contactInformation[].afacContactInformation.telephoneNumber`. |
| Standort und Station · Zugang | `accessibility[].value`. `operatingHours.afacOpenAllHours` ist ein leeres Objekt und bedeutet durchgehend geöffnet. Die Alternative `afacOperatingHoursSpecification` enthält `idG`, `versionG` und `overallPeriod`. Darin stehen `overallStartTime`, `validPeriod[].recurringTimePeriodOfDay[]` mit `startTimeOfPeriod` und `endTimeOfPeriod`, sowie `validPeriod[].recurringDayWeekMonthPeriod[].comDayWeekMonth.applicableDay[].value`. Die Liste `exceptionPeriod[]` war leer. |
| Station · Ausstattung | `totalMaximumPower`, `numberOfRefillPoints`, `authenticationAndIdentificationMethods[].value`, `userInterfaceLanguage[]`, `serviceType[].serviceType.value`, `supplementalFacility[].afacSupplementalEquipment` mit `idG`, `versionG` und `equipmentType.value`. |
| Stellplatzgruppe | `dedicatedParkingSpaces[]` mit `idG`, `versionG`, `numberOfSpaces`, `accessibility[].value`, `amenities.illuminated`, `amenities.roofed`. Unter `applicableForVehicles[]` stehen `fuelType[].value`, `vehicleType[].value`, `heightCharacteristic[]` mit `comparisonOperator.value` und `vehicleHeight`, sowie `comVehicleCharacteristicsExtensionG.vehicleCharacteristicsExtended.euVehicleCategory[].value`. |
| Ladepunkt · Technik | `deliveryUnit.value`, `currentType.value`, `numberOfConnectors`, `availableVoltage[]` (V), `availableChargingPower[]` (W), `connector[]` mit `connectorType.value` und `maxPowerAtSocket` (W). Auch die Stationsleistung `totalMaximumPower` ist in Watt angegeben. |
| Ladepunkt · Preise | `electricEnergy[].isGreenEnergy`. Unter `electricEnergy[].energyRate[]` stehen `idG`, `ratePolicy.value`, `lastUpdated`, `applicableCurrency[]`, `payment.paymentMeans[].value` und `energyPrice[]`. Jeder Preis hat `priceType.value`, `value`, `taxIncluded` und `taxRate`. Beim Minutenpreis kommt `timeBasedApplicability` mit `fromMinute` und `toMinute` hinzu. |
| Dynamischer Austausch | `messageContainer.exchangeInformation.exchangeContext` enthält `codedExchangeProtocol.value`, `exchangeSpecificationVersion` und `supplierOrCisRequester.name`. Daneben enthält `dynamicInformation` die Felder `exchangeStatus.value` und `messageGenerationTimestamp`. |
| Dynamische Statusobjekte | Standort, Station und Ladepunkt haben jeweils `reference.targetClass`, `reference.idG`, `reference.versionG`. Standort und Ladepunkt führen `lastUpdated`. Am Ladepunkt steht `status.value`. |
