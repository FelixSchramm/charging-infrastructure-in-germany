# AFIR: Push statt Pull, Entscheidung und Messwerte (04.12.2026)

Dieses Dokument hält fest, warum die dynamischen Abos auf Push umgestellt
werden, über welchen Weg hal dafür erreichbar wird und in welcher Reihenfolge.
Grundlage ist der erste Betriebstag auf hal (Deploy #91, Abstimmung #143).

## Was ein Paket ist

Ein Paket ist eine einzelne Nachricht der Mobilithek für genau ein Abo: ein
DATEX-II-v3-`messageContainer` (JSON, gzip). Bei dynamischen Abos enthält es
Statusmeldungen zu Standorten und Ladepunkten, meist nur die Änderungen seit
dem vorigen Paket. Beim Pull liefert jede Anfrage genau ein Paket, beim Push
schickt die Mobilithek jedes Paket einzeln per `POST`.

## Warum Pull nicht reicht

Wie stark ein Anbieter beim Pull zurückfällt, hängt nicht von der Zahl seiner
Ladepunkte ab, sondern davon, wie viele Pakete er erzeugt. Manche Anbieter
bündeln viele Statusänderungen in ein Paket, andere schicken jede Änderung
einzeln.

Auswertung der Rohdaten vom 04.12.2026 (ca. 09–15 Uhr UTC, Pull mit
Paketlimit 40). Die Paketzahl ist das, was abgeholt werden konnte, nicht das,
was der Anbieter erzeugt hat. Statusmeldungen zählen Standort- und
Ladepunkt-Einträge zusammen, „2“ heißt also meist ein Ladepunkt.

| Anbieter (Kennung) | Pakete | Größe je Paket (Median) | Statusmeldungen je Paket (Median) |
|---|---|---|---|
| eRound | 1.862 | 16 KB | 38 |
| Monta (MON) | 1.851 | 1,0 KB | 2 |
| Wirelane | 1.778 | 1,6 KB | 3 |
| EnBW | 1.666 | 2,5 KB | 4–5 |
| Tesla (TSL) | 1.651 | 1,6 KB | 2 |
| chargecloud | 1.625 | 9,4 KB | 24 |
| vaylens | 1.585 | 11 KB | 16 |
| UFC | 765 | 21 KB | 49 |

Insgesamt kamen in dieser Zeit knapp 26.000 dynamische Pakete von 43 Abos an.

Tesla und Monta schicken praktisch jede Statusänderung als eigenes Paket.
Tesla erzeugt laut Live-Test (30.11.2026) etwa 1,8 Pakete pro Sekunde, Pull
schafft je Abo deutlich weniger. Trotz Abstimmung (Timeout 60 s, Paketlimit
40, siehe RUNBOOK „Abruf abstimmen“) wuchs der Rückstand von Tesla am
04.12.2026 auf 329 min, bei Monta lag er bei etwa 70 min. Etwa 30 % aller
Drains enden am Paketlimit, auch andere Anbieter stauen also leicht.

## Platzbedarf von Push

Tesla allein: etwa 155.000 Pakete pro Tag × 1,6 KB ≈ 250 MB unkomprimiert,
gzip-komprimiert deutlich weniger. Bei 7 Tagen Aufbewahrung auf der microSD
unkritisch. Für alle Abos wird die Menge nach dem Tesla-Test gemessen, bevor
weitere Abos umgestellt werden.

## Entscheidung: Cloudflare Tunnel

| | Cloudflare Tunnel | Tailscale Funnel |
|---|---|---|
| Kosten | Domain, ca. 5–15 € im Jahr; Tunnel, Zertifikat und DDoS-Schutz im Free-Tarif | 0 € (Adresse `….ts.net` vorhanden) |
| Eigene Domain | ja, nötig | nicht möglich |
| DDoS-Schutz, Firewall, Rate-Limit | ja | nein |
| Bandbreite | für den Zweck ausreichend | begrenzt, Grenze nicht dokumentiert |
| Läuft schon auf hal | nein | ja (für einen anderen Dienst) |
| Passt zum Rest | R2 und Dashboard liegen bei Cloudflare | – |

Beide Wege öffnen keinen Port am Router und verbergen die Heim-IP; der Pi baut
die Verbindung selbst nach außen auf. Schutz des Empfängers in beiden Fällen
über den geheimen Token im Pfad.

Entschieden: **Cloudflare Tunnel** für den Dauerbetrieb. Tailscale Funnel
bleibt Ausweichweg, falls die Domain auf sich warten lässt; ein späterer
Umzug heißt im Portal nur die Adresse ändern.

## Domain beschaffen

- Über Cloudflare Registrar (Dashboard → Domain Registration): Einkaufspreis,
  z. B. `.com` ca. 10–11 $ im Jahr. Cloudflare verkauft (Stand Kenntnis)
  keine `.de`.
- `.de` bei einem anderen Anbieter (z. B. INWX, Netcup, ca. 5 € im Jahr),
  dann im kostenlosen Cloudflare-Konto als Zone anlegen und die zwei
  Cloudflare-Nameserver beim Anbieter eintragen.
- Ein Tunnel unter `trycloudflare.com` ist ungeeignet, weil sich die Adresse
  bei jedem Neustart ändert.

## Reihenfolge

1. Domain beschaffen, auf hal `cloudflared tunnel login` (Felix).
2. Dienst `cloudflared` in Compose und Tunnel-Abschnitt im RUNBOOK (Issue
   aus #95 heraus).
3. Token erzeugen, `afir-receiver` starten, von außen mit einem Fixture-Paket
   testen (Quittung, Zeile in den Rohdaten).
4. Tesla im Portal auf Push umstellen, in `subscriptions.json` `"mode": "push"`.
5. Einen Tag messen: Pakete pro Minute, einzeln oder gebündelt, Snapshot nach
   dem Umstellen, Platz pro Tag, Herzschlag-Lücken.
6. Danach Monta, dann die übrigen dynamischen Abos in Gruppen umstellen, je
   nach Platz auf der microSD bzw. nach dem Umzug auf die SSD (#62).
