# AFIR Runbook (`hal` / Raspberry Pi OS)

Betriebsanleitung für die AFIR-Pipeline auf `hal`. Die Abschnitte zu Zertifikat,
Pull-Collector und Speicherpflege werden in #73 ergänzt, der Tagesdienst in #88.

## Push-Empfänger (`afir-receiver`)

Der Dienst `afir-receiver` nimmt dynamische Pakete entgegen, die die Mobilithek
per HTTPS-Push über den Cloudflare-Tunnel (#95) schickt. Der Container ist nur
im internen Docker-Netz unter `http://afir-receiver:8080` erreichbar und öffnet
keinen Port auf dem Host.

### 1. Geheimen Token erzeugen

Einen zufälligen Token für den Push-Pfad erzeugen (der Befehl gibt 48 zufällige
Hex-Zeichen aus):

```bash
openssl rand -hex 24
```

Den erzeugten Wert in der privaten `.env`-Datei außerhalb des Repositories
(z. B. `~/docker/afir/secrets/.env`) als `AFIR_PUSH_TOKEN=<Wert>` eintragen.
Diesen Token nie ins Git-Repository committen.

### 2. Push-Empfänger bauen und starten

Aus dem Verzeichnis `etl/afir/deploy/` mit der privaten `.env`-Datei starten
(`build` baut das gemeinsame Image, `up -d afir-receiver` startet den Dienst im
Hintergrund):

```bash
docker compose --env-file ~/docker/afir/secrets/.env build afir-receiver
docker compose --env-file ~/docker/afir/secrets/.env up -d afir-receiver
```

Prüfen, ob der Container läuft und der Healthcheck (`GET /health`) grün
(`healthy`) ist:

```bash
docker compose --env-file ~/docker/afir/secrets/.env ps
```

Live-Logs verfolgen (beenden mit `Strg+C`; der Token und Abo-IDs erscheinen
dort bewusst nicht):

```bash
docker compose --env-file ~/docker/afir/secrets/.env logs -f afir-receiver
```

### 3. Adresse in der Mobilithek hinterlegen

In `~/docker/afir/secrets/subscriptions.json` das jeweilige dynamische Abo mit
`"mode": "push"` markieren, damit der Pull-Collector es überspringt.

Im Mobilithek-Portal beim Push-Abo als Zieladresse eintragen:

```text
https://afir.<domain>/push/<AFIR_PUSH_TOKEN>/<subscription_id>
```

Die `<subscription_id>` am Ende des Pfads ordnet jedes Paket eindeutig dem
passenden `offer_id` aus `subscriptions.json` zu. Alternativ funktioniert auch
`https://afir.<domain>/push/<AFIR_PUSH_TOKEN>` (Zuordnung dann über
`tableReference` bzw. `publicationCreator.nationalIdentifier`, unbekannte
Angebote landen verlustfrei unter `offer_id=unknown`).

### 4. Eingang und Herzschlag prüfen

Prüfen, ob Rohpakete im Datenverzeichnis ankommen (listet die zuletzt
geänderten Stundendateien auf):

```bash
ls -lt "${AFIR_HOST_DATA_DIR}/raw/afir/dyn/"offer_id=*/date=*/*.jsonl.gz | head
```

Prüfen, ob jede Minute ein Herzschlag (`"source": "receiver"`, `"alive": true`)
im Abrufprotokoll landet (gibt die letzten 5 Zeilen aus):

```bash
tail -n 5 "${AFIR_HOST_DATA_DIR}/raw/afir/fetchlog/"date=*/*.jsonl
```

### 5. Häufige Fehler beim Push-Empfänger

- **Container startet immer neu (Exit-Code 2):** `AFIR_PUSH_TOKEN` fehlt in der
  `.env`-Datei oder `subscriptions.json` ist ungültig (`docker compose logs afir-receiver`
  zeigt die Ursache).
- **Mobilithek meldet HTTP 404:** Pfad oder `AFIR_PUSH_TOKEN` in der Portal-URL
  stimmt nicht mit der `.env`-Datei überein.
- **Mobilithek meldet HTTP 413:** Paket überschreitet das Größenlimit von 50 MB
  (roh oder entpackt).
- **Mobilithek meldet HTTP 500:** Schreibfehler im Datenverzeichnis (meist Platte
  voll — mit `df -h` prüfen). Die Mobilithek wiederholt fehlgeschlagene
  Push-Pakete nicht; betroffene Pakete stehen als `ERROR`-Meldung im Log.
