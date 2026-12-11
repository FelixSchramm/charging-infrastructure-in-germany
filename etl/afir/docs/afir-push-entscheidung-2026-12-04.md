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

## Entscheidung: Tailscale Funnel

| | Tailscale Funnel (gewählt) | Cloudflare Tunnel (Alternative) |
|---|---|---|
| Kosten | 0 € (Free-Tarif, Adresse `<host>.<tailnet>.ts.net` vorhanden) | Domain ca. 5–15 € im Jahr, Rest im Free-Tarif |
| Eigene Domain | nicht möglich, Name `….ts.net` | ja, nötig |
| Zertifikat | automatisch (Let's Encrypt), TLS endet auf hal | automatisch, TLS endet bei Cloudflare |
| DDoS-Schutz, Firewall, Rate-Limit | nein | ja |
| Bandbreite | begrenzt, Grenze nicht dokumentiert | für den Zweck ausreichend |
| Läuft schon auf hal | ja (Funnel aktiv für einen anderen Dienst) | nein (`cloudflared` fehlt) |

Beide Wege öffnen keinen Port am Router und verbergen die Heim-IP; der Pi baut
die Verbindung selbst nach außen auf. Schutz des Empfängers in beiden Fällen
über den geheimen Token im Pfad.

Entschieden (04.12.2026): **Tailscale Funnel**. Gründe: keine Kosten, keine
Domain nötig, läuft auf hal bereits, sofort startklar. Risiken und Gegenmittel:

- **Bandbreite:** Grenze unbekannt. Tesla allein (ca. 250 MB/Tag) ist klein.
  Beim stufenweisen Umstellen Durchsatz und Herzschlag-Lücken beobachten.
  Wird Funnel zum Engpass, auf Cloudflare Tunnel umziehen (Domain nötig);
  im Portal ändert sich dann nur die Adresse.
- **Kein DDoS-Schutz und kein Rate-Limit:** Der Empfänger antwortet bei
  falschem Token mit 404, ohne den Body zu lesen, und begrenzt die Body-Größe.
  Token lang und zufällig halten, nie veröffentlichen.
- **Öffentlicher Name:** Der Tailnet-Name ist über Funnel ohnehin öffentlich.
  Er gehört nicht ins Repository (Doku nutzt Platzhalter).

## Wie Funnel und Empfänger zusammenspielen

- `afir-receiver` lauscht zusätzlich auf `127.0.0.1:8080` des Hosts (nur
  lokal, nicht im LAN), damit `tailscaled` ihn erreicht.
- Funnel leitet nur den Pfad `/push` weiter, andere Pfade auf demselben
  Funnel bleiben unberührt:
  `tailscale funnel --bg --set-path /push http://127.0.0.1:8080/push`
- Adresse im Portal:
  `https://<host>.<tailnet>.ts.net/push/<AFIR_PUSH_TOKEN>/<subscription_id>`
- `/health` wird nicht öffentlich freigegeben.

## Reihenfolge

1. Compose: Host-Port `127.0.0.1:8080` für `afir-receiver`, RUNBOOK-Abschnitt
   für Funnel (#147).
2. Token erzeugen, `afir-receiver` starten, Funnel-Pfad `/push` setzen, von
   außen mit einem Fixture-Paket testen (Quittung, Zeile in den Rohdaten).
3. Tesla im Portal auf Push umstellen, in `subscriptions.json` `"mode": "push"`.
4. Einen Tag messen: Pakete pro Minute, einzeln oder gebündelt, Snapshot nach
   dem Umstellen, Platz pro Tag, Herzschlag-Lücken, Funnel-Durchsatz.
5. Danach Monta, dann die übrigen dynamischen Abos in Gruppen umstellen, je
   nach Platz auf der microSD bzw. nach dem Umzug auf die SSD (#62) und nach
   dem beobachteten Funnel-Durchsatz.

## Stand 09.12.2026: Tesla per Push

Schritte 1–3 sind erledigt. Tesla (dynamisch) läuft seit 09:12 UTC nur noch
per Push, das statische Tesla-Abo bleibt bei Pull.

- **Funnel trägt die Last:** nach dem Umstellen 195–290 Pakete/min (3–5/s), alle
  mit `ack` quittiert; Test von außen (falscher Token 404, `/health` über Funnel
  404, Fixture 200 mit `ack`).
- **Erst der Puffer:** Die Mobilithek liefert nach dem Umstellen zuerst den
  aufgelaufenen Puffer ab dem letzten Snapshot (2,5 MB, Daten von 08:00 UTC),
  bei ca. 1 h Rückstand. Weil sie etwa doppelt so schnell liefert, wie Tesla
  neue Pakete erzeugt, schrumpft der Rückstand.
- **Pause nach Fehlzustellung:** Nach 25 s hörte die Zustellung auf, kurz bevor
  der Empfänger neu gestartet wurde (wahrscheinlich eine hängende, dann
  abgebrochene Anfrage). Die Mobilithek nahm die Zustellung nicht von selbst
  wieder auf. Im Portal einmal Pull und wieder Push gespeichert: Sie lief genau
  beim nächsten Paket weiter. Bei dieser **kurzen** Pause ging kein Paket
  verloren, der Puffer hielt sie. Bei einer langen Pause gilt das nicht, siehe
  Stand 10.12.2026.
- **Testanfrage:** „Verbindung testen“ schickt ein Paket mit `testRequest`-Feldern,
  das der Empfänger als echtes Paket speichert (Folge-Issue).
- Ablauf und Fehlerbilder im RUNBOOK, Abschnitt 4.3 und 4.5.

Weiter mit Schritt 4 (einen Tag messen), danach Monta.

## Stand 10.12.2026: lange Pause, Pakete verworfen

Inzwischen liefen Tesla, EnBW und Monta per Push. Der Deploy von #151/#152
startete `afir-receiver` am 09.12. um 17:52 MEZ neu, danach pausierte die
Mobilithek alle drei Push-Abos. Der Empfänger blieb `healthy`, der Herzschlag
zeigte durchgehend `0` Pakete. „Verbindung testen“ am 10.12. setzte die
Zustellung nicht fort, erst Pull → Push speichern um 09:27–09:30 MEZ.

**Antwort auf die offene Frage „Verwirft die Mobilithek Pakete bei großem
Rückstand?“: Ja, je nach Angebot.** Erste Daten nach dem Wiederanstoßen
(`publicationTime`):

| Abo | Daten ab | Ergebnis |
|---|---|---|
| Tesla | 10.12. 08:59 MEZ | rund 15 h verloren |
| Monta | 10.12. 09:04 MEZ | rund 15 h verloren |
| EnBW | 09.12. 12:45 MEZ | ganzer Rückstand nachgeliefert |

Erklärung: Ein neuer Snapshot leert den Puffer eines Abos (Testbericht vom
30.11.2026). Nachgeliefert wird nur, was seit dem letzten Snapshot gepuffert
ist. Tesla erreicht die Grenze von 3.500 Deltas bei rund 1,8 Deltas/s etwa alle
30 min, das passt zum Datenbeginn rund 30 min vor dem Wiederanstoßen. EnBW
schickt offenbar keine regelmäßigen Snapshots und behält deshalb den ganzen
Rückstand.

Am 11.12.2026 wiederholte sich das: Ein von Unattended-Upgrades geplanter
Neustart von hal um 04:00 pausierte alle drei Push-Abos für rund 13 h
(Kommentar in #95, RUNBOOK „Neustarts von `hal`“).

Folgen:

- Jeder Neustart des Empfängers (Deploy, Reboot, Docker-Update) kostet ohne
  Gegenmaßnahme Daten. Deploys starten ihn deshalb nur noch, wenn sich etwas
  an ihm geändert hat, danach folgt die Checkliste zum Wiederanstoßen
  (RUNBOOK, Abschnitte 2 und 4.6, #154).
- Ein Wächter meldet Stillstände nach 15 min im Log, unter `/status` und
  optional per Telegram (#153).
- Die Abdeckung zählt Minuten mit Herzschlag, aber ohne Pakete nur noch bis
  `AFIR_CURSOR_MAX_AGE_MIN` als abgedeckt (#156).
