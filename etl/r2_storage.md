# r2_storage.py

Speicherort der Pipeline-Daten ist ein Cloudflare-R2-Bucket, nicht mehr das Git-Repo.
Die ETL-Skripte schreiben dorthin, das Dashboard liest von dort.

## Zugangsdaten

Vier Umgebungsvariablen, in GitHub als Actions-Secrets und in Streamlit Cloud als Secrets:

| Variable | Inhalt |
|---|---|
| `R2_ENDPOINT` | `https://<Konto-ID>.r2.cloudflarestorage.com` |
| `R2_BUCKET` | Name des Buckets: `charging-infrastructure` |
| `R2_ACCESS_KEY_ID` | Schlüssel-ID |
| `R2_SECRET_ACCESS_KEY` | Geheimer Schlüssel |

GitHub bekommt einen Token mit Lese- und Schreibrecht, Streamlit Cloud einen reinen
Lese-Token. Beide gelten nur für diesen einen Bucket.

Lokal: `.env` mit denselben Variablen anlegen (steht in `.gitignore`) und mit
`uv run --env-file .env ...` starten.

Die AFIR-Pipeline auf `hal` (`etl/afir/publish.py`) nutzt eigene Variablen
`AFIR_R2_ENDPOINT`, `AFIR_R2_BUCKET`, `AFIR_R2_ACCESS_KEY_ID` und
`AFIR_R2_SECRET_ACCESS_KEY`. `_client`, `read_parquet` und `write_parquet` nehmen dafür
den optionalen Parameter `env_prefix` (Standard `R2`); bestehende Aufrufer ändern sich
nicht. Die Prüfung steckt in `check_plausible(df, key, df_previous, count_column,
min_keep_ratio)`, die auch einzeln aufgerufen werden kann.

## Lösch- und Überschreibkonzept

- **Feste Objektnamen.** Jeder Datensatz hat genau einen Schlüssel
  (`bnetza/combined_ladestation_ladepunkt.parquet`, `kba/kba_ev_bestand.parquet`; `afir/` ist für das AFIR-Epic #60 reserviert). Ein Upload
  ersetzt die alte Datei. R2 hat keine Versionierung eingeschaltet, es sammelt sich
  also nichts an.
- **Erst prüfen, dann überschreiben.** `write_parquet` bricht ab, wenn die neuen Daten
  leer sind oder weniger als 90 % der Einheiten der alten Datei enthalten
  (Stationen bzw. Zulassungsbezirke). Das API-Skript prüft vorher zusätzlich Spalten,
  Datumsformat und Regionen (`validate` in `update_data_official.py`).
- **Kein Halbzustand.** Ein Upload wird in R2 erst sichtbar, wenn er vollständig ist.
  Das Dashboard sieht immer die alte oder die neue Datei.
- **Kein Zurück.** Ohne Versionen gibt es keinen Stand von gestern. Die Quelle (BNetzA,
  KBA) kann jederzeit neu geladen werden, und die Prüfung verhindert, dass schlechte
  Daten gute ersetzen.

## Datenstand

Der Datenstand wird als Objekt-Metadatum `datenstand` an die Ladepunkt-Datei gehängt.
Das Dashboard liest ihn mit und zeigt ihn im Kopfbereich an.
