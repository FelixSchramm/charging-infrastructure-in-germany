# Geringe Abdeckung bei SMATRICS, Grid & Co und Volkswagen (#155)

Auswertung am **11. Dezember 2026** auf hal, mit den Rohdaten der dynamischen
Angebote vom 04.–11.12.2026, dem Stammdaten-Snapshot `afir_sites` vom 10.12. und
dem Qualitätsbericht `afir_quality` vom 08.–10.12. Mittlere Abdeckung über alle
Betreiber: 92 %. [Issue #155](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/155) ·
[Epic #60](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/60)

| Betreiber | dyn. Angebot | Abdeckung 08./09./10.12. | Ursache | Liegt es an uns? |
|---|---|---|---|---|
| SMATRICS | [`961319990963605504`](https://mobilithek.info/offers/961319990963605504) | 0 / 0 / 0 % | Seit April nur Deltas, wir arbeiten einen Puffer ab, der im April beginnt | Nein (Betreiber); die Aufholzeit können wir beeinflussen |
| Grid & Co | [`1004756865530970112`](https://mobilithek.info/offers/1004756865530970112) | 0,2 / 0,2 / 0,2 % | Das Angebot meldet nur 4 Ladepunkte, der Nenner zählt 2.009 | Teilweise: falscher Nenner, evtl. falsches Abo |
| Volkswagen Group Charging | [`983006934617260032`](https://mobilithek.info/offers/983006934617260032) | 6,1 / 8,1 / 10,2 % | Jedes Paket ist ein „Snapshot“ mit genau einem Ladepunkt | Nein (Betreiber) |

## SMATRICS: Puffer seit April, kein zweiter Snapshot

- Das erste Paket nach dem Abo (04.12.2026, 09:10 UTC) war der einzige Snapshot,
  mit `publicationTime` **23.04.2026**. Alle 59.358 Pakete danach sind
  `deltaPull`, etwa eines pro Minute mit 0–11 Ladepunkten.
- Auch `Last-Modified` der Mobilithek liegt im Frühjahr. Die Daten sind also
  wirklich alt, der Zeitstempel ist nicht falsch. Weil nur ein neuer Snapshot
  den Puffer leert und SMATRICS keinen mehr schickt, hält die Mobilithek
  alles seit dem 23.04. vor.
- Unser Fortschritt (`publicationTime` des ersten und letzten Pakets je Abruftag):

  | Abruftag | Pakete | Daten von … bis |
  |---|---|---|
  | 04.12. (ab 09:10 UTC) | 3.983 | 23.04. – 28.04. |
  | 05.12. | 8.040 | 28.04. – 07.05. |
  | 06.12. | 7.681 | 07.05. – 16.05. |
  | 07.12. | 7.719 | 16.05. – 25.05. |
  | 08.12. | 7.365 | 25.05. – 03.06. |
  | 09.12. | 8.588 | 03.06. – 13.06. |
  | 10.12. | 9.878 | 13.06. – 24.06. |
  | 11.12. (bis 16 UTC) | 6.105 | 24.06. – 01.07. |

  Jeder Abruf endet mit `limit` (40 Pakete pro Durchgang). Wir holen etwa
  9–11 Tage pro Tag auf. Bis Dezember fehlen noch rund 160 Tage, also bei
  diesem Tempo **etwa 16 Tage**.
- **Abdeckung 0 %:** Nach `events.py` (#77) macht nur ein Snapshot einen
  Ladepunkt gültig, Deltas schreiben die Gültigkeit nur fort. Am 04.12. machten
  Lücken in der Einrichtungsphase die Punkte nach dem einzigen Snapshot wieder
  ungültig (654 `gap`-Events in `afir_events`). Seitdem kam kein Snapshot mehr.
  Die rund 6.000–8.000 Delta-Events pro Tag tragen zwar Status, aber jeder
  SMATRICS-Punkt bleibt in `afir_daily` `unknown`. Das bleibt auch nach dem
  Aufholen so, solange SMATRICS keinen Snapshot schickt. Das AFIR-Profil
  verlangt spätestens nach 3.500 Deltas oder 6 h einen.
- Hypothese (c), falsche IDs, trifft nur am Rand zu: 251 der 269 Ladepunkte in
  den Deltas vom 10.12. stehen in den Stammdaten (statisches Angebot
  `980809280034390016`, 316 Ladepunkte). Die übrigen 18 (`DE*SMA*EDE…`)
  gibt es in den aktuellen Stammdaten nicht mehr, wahrscheinlich, weil die
  Deltas aus dem Juni stammen.

**Möglichkeiten:**

1. SMATRICS oder die Mobilithek auf den fehlenden Snapshot hinweisen (manuell).
2. Schneller aufholen: Ein eigenes Paketlimit je Abo (`max_packages_per_drain`
   in `subscriptions.json`, Issue #155, Punkt 2) würde aus 16 Tagen wenige
   Tage machen. Das ändert nichts an der Abdeckung, solange kein Snapshot kommt.
3. Bei Angeboten ohne Snapshots einen Ladepunkt schon durch ein Delta mit
   ausdrücklichem `status` gültig machen (Option je Abo). Das widerspricht der
   bisherigen Regel aus #77 und braucht eine eigene Entscheidung.

## Grid & Co: 4 Ladepunkte im Abo, 2.009 im Nenner

- Alle 1.627 Pakete seit dem 04.12. sind Snapshots mit denselben **4**
  Ladepunkten (Lag unter 2 min, alle `available`). Der Abruf verpasst nichts.
  Hypothese „304 trotz neuer Daten“ trifft nicht zu.
- Die 4 Ladepunkte gehören zum statischen Angebot `1004450433724211200`
  (4 Ladepunkte, Standort „Flavia HQ Parkplatz_2“, `DE*FVA`, Betreiber-ID
  `1234567`). Das sieht nach einem Test- oder Demostandort aus.
- Grid & Co hat ein zweites statisches Angebot, `984104561811357696`, mit 2.075
  Ladepunkten mehrerer Betreiber (`DE*RBG`, `DE*EAM`, `DE*GUC`, …). Beide
  Angebote nutzen dieselbe Tabellen-ID `DEGUGEGUCTABLEID`, und nur sie teilen sich
  eine Tabellen-ID.
- Die Lückenbehandlung in `events.py` ordnet einem dynamischen Angebot alle
  Punkte der referenzierten Tabelle zu (`by_table`). Deshalb landen die
  Punkte beider statischen Angebote im Nenner, und die Abdeckung von 4 Punkten
  erscheint als 0,2 %.

**Möglichkeiten:**

1. Im Portal prüfen, ob Grid & Co ein zweites dynamisches Angebot für die
   2.075 Ladepunkte hat, und es abonnieren (manuell). Die Nummern legen das
   nahe: Das dynamische Angebot `100475…` passt zeitlich zum statischen
   `100445…`, zum statischen `984104…` fehlt ein dynamisches.
2. Die Zuordnung über die Tabellen-ID nur nutzen, wenn sie eindeutig zu einem
   statischen Angebot gehört (Code, `events.py`).

## Volkswagen Group Charging: „Snapshots“ mit einem Ladepunkt

- Alle 2.667 Pakete seit dem 04.12. sind `snapshotPull` mit **genau einem**
  Ladepunkt, Lag unter 2 min. Am 10.12. waren es 455 Pakete für 225
  verschiedene Ladepunkte, alle in den Stammdaten (statisches Angebot
  `983008874583728128`, 8.602 Ladepunkte). Es gibt keine ID-Probleme und
  keinen Rückstand.
- VW schickt also einzelne Änderungen und kennzeichnet sie als Snapshot. Einen
  vollständigen Snapshot gab es in sieben Tagen nicht. Weil jedes Paket als
  Snapshot zählt, wird jeder gemeldete Punkt gültig. Ein Punkt, dessen Status
  sich nie ändert, bleibt `unknown`. Die Abdeckung steigt deshalb langsam mit
  dem Carry-in (6,1 → 8,1 → 10,2 %) und bleibt bei Punkten, die sich nicht
  ändern, dauerhaft niedrig.

**Möglichkeit:** VW oder die Mobilithek auf den fehlenden vollständigen
Snapshot hinweisen (manuell). Auf unserer Seite lässt sich nichts nachholen.

## Für den Qualitätsbericht

Alle drei Fälle lassen sich aus Daten erkennen, die `afir_quality` schon hat
oder leicht bekommen kann. Daraus ließe sich eine Ursache-Spalte ableiten
(Issue #155, Punkt 5):

| Ursache | Erkennbar an |
|---|---|
| Rückstand | `publicationTime` liegt Stunden oder Tage vor dem Abruf, Abrufe enden mit `limit` |
| keine Snapshots | `snapshot_count = 0`, `delta_count > 0` |
| Ein-Punkt-Snapshots | Snapshots mit im Mittel ≤ 1 Ladepunkt |
| Nenner zu groß | Tabellen-ID gehört zu mehreren statischen Angeboten |
