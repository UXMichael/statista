# statista

Python-Client für die GENESIS-Webservices (REST/JSON, Version 2020) von

| Datenbank | Basis-URL |
|---|---|
| GENESIS-Online (Destatis) | `https://genesis.destatis.de/genesisWS/rest/2020/` |
| Regionaldatenbank Deutschland | `https://www.regionalstatistik.de/genesisws/rest/2020/` |

Beide Datenbanken laufen auf GENESIS und haben dieselbe API. Beide veröffentlichen
eine OpenAPI-3.0-Spezifikation (`…/rest/2020/GOJsonApi.json`); Kopien davon liegen in
`src/statista/specs/`, und der Client liest seine 45 Methoden samt erlaubter
Parameter direkt daraus. Aktualisieren mit `uv run python scripts/update_specs.py`.
Zusätzlich gilt die Anwenderdokumentation Version 5.1 (Juni 2026).
Wie dort gefordert, werden alle Methoden per **POST** aufgerufen, die
Zugangsdaten stehen im **HTTP-Header** (`username`, `password`), alle anderen
Parameter als `application/x-www-form-urlencoded` im Body.

## Installation

```bash
uv sync            # bzw. pip install -e ".[pandas]"
```

## Zugangsdaten

Für alle Methoden außer `whoami` ist eine Anmeldung nötig, entweder mit dem
persönlichen API-Token (nach Login auf der Weboberfläche unter
„Webservice-Schnittstelle (API)“) oder mit Benutzername und Passwort.
Aufträge für große Tabellen (`job=true`) gehen nur mit Benutzername/Passwort.
Der Gastzugang `GAST`/`GAST` besteht zwar `logincheck`, darf aber keine Kataloge
oder Daten abrufen (Fehler 15). Ohne Anmeldung gehen nur `whoami` und `qualitysigns`.

Der Client liest sie aus Umgebungsvariablen:

```bash
DESTATIS_TOKEN=...                 # oder DESTATIS_USERNAME / DESTATIS_PASSWORD
REGIONALSTATISTIK_TOKEN=...        # oder REGIONALSTATISTIK_USERNAME / _PASSWORD
# Kurzformen _USER / _PWD werden ebenfalls erkannt
```

## Verwendung in Python

```python
from statista import GenesisClient

with GenesisClient.from_env("regionalstatistik") as rs:
    rs.logincheck()
    print(rs.find("Bevölkerung", category="tables")["Tables"][:5])
    tabellen = rs.tables("12411*")

    # Tabelle als Flatfile-CSV (kommt gezippt, wird transparent entpackt)
    datei = rs.tablefile("12411-01-01-4", regionalkey="05*", startyear=2020)
    df = datei.dataframe()        # pandas.DataFrame
    datei.save("12411-01-01-4.zip")

with GenesisClient.destatis(token="...") as de:
    meta = de.metadata("table", "12411-0001")
    roh = de.call("catalogue", "modifieddata", date="01.12.2026")  # jede Methode
```

Ist eine Tabelle zu groß für den direkten Abruf, legt `tablefile()` automatisch
einen Auftrag an, wartet auf das Ergebnis und lädt es über `data/resultfile`.

Fehler aus dem `Status` der Antwort werden als Exceptions geworfen:
`GenesisError`, `GenesisAuthError`, `GenesisNoDataError` (Code 104) und
`GenesisJobPending` (Code 99).

## Kommandozeile

```bash
uv run statista whoami
uv run statista --db regionalstatistik logincheck
uv run statista --db regionalstatistik find "Arbeitslose"
uv run statista tables "12411*"
uv run statista --db regionalstatistik download 12411-01-01-4 --regionalkey "05*" -o bev.zip
```

## Bekannte Eigenheiten der Server (Live-Test 20.12.2026)

- `download -o datei.csv` entpackt das von GENESIS gelieferte ZIP; mit `-o datei.zip` bleibt es gepackt.
- Regionalstatistik: `find` antwortet oft mit HTTP 500 oder ohne Treffer. Tabellen besser über
  `tables "12411*"` suchen.
- Destatis: Die Tabellen `12411-0001` ff. sind im Katalog gelistet, liefern aber Fehler 7000
  („kein Datenquader gefunden“). Andere Tabellen, z.B. `61111-0001`, laden normal.
- Bei vielen Anfragen kurz hintereinander setzt Regionalstatistik die Verbindung zeitweise zurück.

## Oberfläche (Docker)

`docker compose up -d` startet zusätzlich zu Speicher und Datenbank die Oberfläche unter
**http://localhost:8080** (Dienst `ui`). Alle Ports sind nur vom eigenen Rechner aus
erreichbar (`BIND_ADDR=127.0.0.1`); die Oberfläche hat keine Anmeldung.

- **Tabellen abrufen:** Suche im zwischengespeicherten Tabellenkatalog (Code wie `12411*`
  oder Stichwort), Detailseite mit Metadaten, Abruf einzelner oder mehrerer Tabellen mit
  Filtern (Jahre, Regionalschlüssel, Merkmale). Gefilterte Abrufe werden als eigene Variante
  abgelegt (`<tabelle>.<hash>.ffcsv.zip`) und überschreiben den Vollabruf nicht.
- **Tabellenkatalog:** wird über „Katalog aktualisieren“ (oder einen Zeitplan) in Postgres
  (`ingest.catalog`) geladen, weil die Kataloganfragen bei beiden Servern Minuten dauern.
  Importe ergänzen ihn nebenbei. Ohne Katalog geht eine Live-Suche nach Codes.
- **Geplante Jobs:** Cron-Zeitpläne (Zeitzone `TZ`, Standard Europe/Berlin) für
  „geänderte Tabellen der letzten n Monate“, „feste Tabellen“ oder „Katalog aktualisieren“.
  Pausieren, sofort ausführen, löschen.
- **Übersicht / Verlauf:** laufende Aufgabe mit Fortschritt und Abbrechen-Knopf,
  Warteschlange, Läufe mit allen Tabellen, gespeicherte Daten mit Download.

Alle Aufgaben laufen nacheinander in einer Warteschlange, damit die GENESIS-Server nie
parallel belastet werden. Ein Lauf hält an, wenn auf dem Datenträger des RustFS-Volumes
weniger als `STATISTA_MIN_FREE_GB` (Standard 10) frei ist. Unter Docker Desktop ist das
der Platz der Docker-VM, nicht der von Laufwerk C:. Deshalb gibt es zusätzlich eine
Obergrenze für den gesamten Rohdaten-Speicher, `STATISTA_MAX_STORAGE_GB` (Standard 20 GB).

## Rohdaten-Speicher (Docker)

`docker-compose.yml` startet einen S3-kompatiblen Objektspeicher (RustFS) und ein
kleines PostgreSQL. Die API-Antworten landen **unverändert** (so wie GENESIS sie
liefert, meist ZIP mit Flatfile-CSV) im Bucket `raw`; Postgres hält nur den
Abrufstatus und den Iceberg-Katalog (eigene DB `iceberg_catalog`, siehe Silver-Schicht).

```bash
cp .env.example .env               # Passwörter und GENESIS-Zugänge eintragen
docker compose up -d               # RustFS (S3 :9000, Konsole :9001), Postgres (:5432), Oberfläche (:8080)
docker compose run --rm ingest     # alle in den letzten 3 Monaten aktualisierten Tabellen holen
docker compose run --rm ingest ingest --months 1 --databases regionalstatistik --selection "12411*"
docker compose run --rm ingest ingest --dry-run   # nur auflisten
```

Ohne Docker für den Import geht es auch lokal: `uv sync --extra storage` und
`uv run statista ingest …` (liest `S3_ENDPOINT_URL`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`,
`DATABASE_URL` aus der Umgebung).

**Was „geändert“ heißt:** `catalogue/modifieddata` seit dem Stichtag liefert
aktualisierte Statistiken und neue Tabellen; jede Statistik wird über
`tables2statistic` in ihre Tabellen aufgelöst. Jede Tabelle wird mit `startyear=1900`
geholt, also als ganze Zeitreihe (ohne `startyear` liefert GENESIS nur die
jüngsten Jahre). Zu große Tabellen laufen als Auftrag und werden am Ende abgeholt.

**Ablage im Bucket `raw`:**

```
<datenbank>/<statistik>/<tabelle>/abruf=<JJJJ-MM-TT>/<tabelle>.ffcsv.zip
<datenbank>/<statistik>/<tabelle>/abruf=<JJJJ-MM-TT>/_meta.json   # Quelle, Parameter, SHA-256, Stand
```

**Abrufstatus** in Postgres, Schema `ingest`: `runs` (ein Eintrag je Lauf),
`fetch_log` (ein Eintrag je Tabelle mit Status `ok`/`no_data`/`error`, S3-Schlüssel,
Größe, Hash) und die Sicht `latest_fetch`. Ein erneuter Lauf überspringt Tabellen,
deren letzter erfolgreicher Abruf nach der letzten Aktualisierung liegt (`--force`
holt trotzdem neu).

**Schonend für die Server:** Anfragen laufen nacheinander mit Mindestabstand
(Destatis 1 s, Regionalstatistik 3 s) und bei Verbindungsabbrüchen oder 5xx mit
Backoff (30 s, 60 s, 120 s …). Die Kataloganfragen dauern bei Destatis teils 20 s.

Weil der Client nur S3 spricht, lässt sich RustFS jederzeit gegen MinIO, Garage oder
AWS S3 tauschen.

### Versionen und Updates

| Dienst | Version | Festgelegt in |
|---|---|---|
| PostgreSQL | 19 (`postgres:19-alpine`) | `docker-compose.yml` |
| Lakekeeper | 0.15.3 (`quay.io/lakekeeper/catalog`) | `LAKEKEEPER_VERSION` in `.env`, sonst `docker-compose.yml` |
| Superset | 6.1.0 | `SUPERSET_VERSION` in `docker/superset/Dockerfile` |

- **Lakekeeper:** Vor jedem Start bringt der Dienst `lakekeeper-migrate` die Katalog-DB
  `iceberg_catalog` auf den Stand der neuen Version. Danach lässt sich nicht mehr auf eine
  ältere Version zurück; vor dem Update also Postgres sichern (siehe unten).
- **Superset:** Das Image wird lokal gebaut. Nach einer Versionsänderung
  `docker compose up -d --build superset superset-init`.

**Postgres-Hauptversion wechseln** (z.B. 19 → 20): Eine neue Hauptversion liest das
Datenverzeichnis der alten nicht. Vorher sichern, danach in ein leeres Volume einspielen:

```bash
docker compose exec -T postgres pg_dumpall -U statista --clean --if-exists > backup/pg_dumpall.sql
docker compose stop
# Image-Tag in docker-compose.yml anheben, altes Volume entfernen oder Volume-Namen ändern
docker compose up -d postgres
docker compose exec -T postgres psql -U statista -d postgres -q -f - < backup/pg_dumpall.sql
docker compose up -d
```

Die Meldungen „current user cannot be dropped“ und „role … already exists“ beim
Einspielen sind harmlos. Das Volume `postgres-db` hängt an `/var/lib/postgresql`
(Layout ab Postgres 18), die Daten liegen darin unter `<Version>/docker`. Der Ordner
`backup/` steht in `.gitignore`.

**Umstieg von Postgres 17 (Volume `postgres-data`):** Den Dump **vor** dem Wechsel auf
den neuen Stand ziehen, solange noch Postgres 17 läuft. Weil das neue Volume
`postgres-db` heißt, startet Postgres 19 leer; die Befehle ab `docker compose up -d postgres`
spielen den Dump dann ein. Das alte Volume bleibt liegen und lässt sich entfernen, wenn alles
läuft (`docker volume ls`, dann `docker volume rm <projekt>_postgres-data`).

## Silver-Schicht (Iceberg)

Aus den Rohdateien entstehen bereinigte Iceberg-Tabellen im Bucket `warehouse`.
Katalog ist [Lakekeeper](https://docs.lakekeeper.io/) (Iceberg-REST, Dienst
`lakekeeper` in `docker-compose.yml`, Metadaten in der Postgres-DB `iceberg_catalog`).
Lakekeeper und das Warehouse `statista` richtet der erste Lauf selbst ein.

```bash
# in .env: LAKEKEEPER_ENCRYPTION_KEY setzen (danach nicht mehr ändern)
docker compose up -d                                # startet jetzt auch Lakekeeper (:8181, Oberfläche /ui)
docker compose run --rm ingest silver               # neue Rohdateien übernehmen
docker compose run --rm ingest silver --retry-errors
docker compose run --rm ingest silver maintain      # alte Snapshots ablaufen lassen, verdichten
```

In der Oberfläche läuft die Übernahme nach jedem Import automatisch
(`STATISTA_SILVER_AUTO=1`, Standard) und lässt sich auf der Übersicht von Hand starten.

**Tabellen:** je Statistik eine Iceberg-Tabelle `<datenbank>.stat_<statistik>`, z.B.
`regionalstatistik.stat_12411`, partitioniert nach `table_code`. Long-Format, eine Zeile je Wert:

| Spalte | Inhalt |
|---|---|
| `table_code` | GENESIS-Tabelle der Zeile |
| `time_code`, `time`, `year` | Zeitmerkmal (`JAHR`, `STAG` …), Zeitpunkt wie geliefert, Jahr als Zahl |
| `region_level`, `region_code`, `region_label` | Regionalebene (`DINSG`, `DLAND`, `KREISE`, `GEMEINDE` …), amtlicher Schlüssel, Name |
| `<merkmal>`, `<merkmal>_label` | je weiteres Merkmal eine Spalte, z.B. `ges = 'GESW'`; `NULL` = Insgesamt |
| `value_variable_code`, `value_unit` | Wertmerkmal (`BEVSTD` …) und Einheit |
| `value`, `value_raw`, `value_flag` | Zahl, Originaltext, Sonderzeichen (`-` `.` `x` `...` `/` `()`) |
| `value_seq` | 1; 2, 3 … wenn GENESIS dieselbe Merkmalskombination mehrfach liefert |
| `row_key` | fachlicher Schlüssel aus allen Merkmalen |
| `source_object_key`, `source_sha256`, `source_fetch_id`, `retrieved_at`, `loaded_at` | Herkunft jeder Zeile |

**Wiederholbar:** Ein vollständiger Abruf ersetzt die Partition seiner Tabelle in einem
Snapshot; gefilterte Abrufe (z.B. nur ein Kreis) werden per Upsert auf
`(table_code, row_key)` eingemischt. Ältere, schon überholte Abrufe werden übersprungen.
Neue Merkmale kommen per Schema-Evolution als neue Spalten dazu. Vor dem Schreiben
wird jede Datei geprüft (Pflichtspalten, vollständige Merkmalsblöcke, gleiche Feldzahl,
eine Statistik je Datei, höchstens ein Regionalmerkmal je Zeile); was nicht passt,
landet mit Fehlertext in `ingest.silver_log` statt in Iceberg.

**Abfragen** in Python (getestet):

```python
from statista.silver import load_catalog   # liest ICEBERG_CATALOG_URI, S3_* aus der Umgebung
t = load_catalog().load_table("regionalstatistik.stat_12411")
con = t.scan(row_filter="table_code == '12411-01-01-4'").to_duckdb("bev")   # pip install duckdb
con.sql("SELECT year, region_label, value FROM bev WHERE region_code = '09564' AND ges IS NULL")
```

DuckDB direkt über den REST-Katalog (braucht die Erweiterung `iceberg`):

```sql
INSTALL iceberg; LOAD iceberg;
CREATE SECRET (TYPE s3, KEY_ID 'statista', SECRET '…', ENDPOINT 'localhost:9000',
               URL_STYLE 'path', USE_SSL false, REGION 'us-east-1');
ATTACH 'statista' AS lake (TYPE iceberg, ENDPOINT 'http://localhost:8181/catalog',
                           AUTHORIZATION_TYPE 'none');
SELECT * FROM lake.regionalstatistik.stat_12411 LIMIT 10;
```

**Lakekeeper-Oberfläche** (http://localhost:8181/ui): „Analyze“ liest die Tabellen
direkt im Browser. Damit das geht, läuft Lakekeeper im Netz von `rustfs`, sodass der
Speicher für Lakekeeper und Browser gleich `http://localhost:9000` heißt. Lakekeeper
holt über STS kurzlebige Zugangsdaten bei RustFS und gibt sie an den Browser weiter,
und RustFS erlaubt Anfragen von `http://localhost:8181` (`S3_CORS_ORIGINS`). Deshalb
muss `S3_PORT` 9000 bleiben. Andere Dienste erreichen Lakekeeper als `rustfs:8181`.
Ein bestehendes Warehouse stellt `statista silver` beim nächsten Lauf selbst um.

Python-Clients nutzen immer ihre eigenen `S3_*`-Werte statt der vom Katalog
ausgegebenen (in Docker `http://rustfs:9000`).

## Auswerten: Trino, Superset und Karten

`docker compose up -d` startet zusätzlich

- **Trino** (http://localhost:8082): SQL-Engine auf den Iceberg-Tabellen. Katalog `iceberg`,
  Schemas `destatis`, `regionalstatistik` und `geo`. Trino liest über Lakekeeper und mit den
  eigenen `S3_*`-Zugangsdaten direkt aus RustFS. Speicher über `TRINO_MEMORY` (Standard 4g).
- **Superset** (http://localhost:8088, Login `SUPERSET_ADMIN_USER`/`SUPERSET_ADMIN_PASSWORD`):
  Tabellen, Filter, Diagramme, Dashboards und Karten im Browser, auf Deutsch. Die Verbindung
  „Statista (Trino)“ legt der Dienst `superset-init` bei jedem Start an; Superset speichert
  Diagramme und Dashboards in der Postgres-DB `superset`.

In `.env` zuerst `SUPERSET_SECRET_KEY` und `SUPERSET_ADMIN_PASSWORD` setzen, dann
`docker compose up -d --build`.

```bash
docker compose exec trino trino          # SQL-Konsole
trino> SELECT year, region_label, value FROM iceberg.regionalstatistik.stat_12411
       WHERE table_code = '12411-01-01-4' AND region_code = '09564' AND ges IS NULL;
```

### Gebietsgrenzen für Karten

```bash
docker compose run --rm ingest geo                       # alle Ebenen, dauert einige Minuten
docker compose run --rm ingest geo --ebenen DLAND,KREISE # nur Länder und Kreise
```

holt die Verwaltungsgrenzen des BKG (VG250, Stand 01.01., Lizenz dl-de/by-2.0,
„© GeoBasis-DE / BKG“) über dessen WFS in WGS84 und legt sie als Iceberg-Tabellen ab:

| Tabelle | Inhalt |
|---|---|
| `geo.regionen` | eine Zeile je Gebiet: `region_level` (`DINSG`, `DLAND`, `REGBEZ`, `KREISE`, `GEMEINDE`), `region_code`, `region_name`, `region_type` (Landkreis, Kreisfreie Stadt …), `land_code`, `iso_3166_2` (Länder, z.B. `DE-BY`), Mittelpunkt `lon`/`lat`, `area_km2`, Umriss `geometry` als GeoJSON |
| `geo.regionen_flaechen` | eine Zeile je Teilfläche (Inseln und Exklaven einzeln), Umriss `umriss` als JSON für die Polygonkarte |

`region_code` ist der amtliche Schlüssel und passt direkt zu `region_code` der Silver-Tabellen
(Land `09`, Regierungsbezirk `091`, Kreis `09564`, Gemeinde `09564000`, Deutschland `DG`). Die
Längen unterscheiden sich je Ebene, ein Join über `region_code` genügt. Nur Landflächen werden
übernommen (ohne Bodensee und Küstenmeer), die Umrisse sind für Karten vereinfacht.
Gemeindeverbände (`GEMVB`) haben keine Grenzen in VG250. Grenzen gelten zum aktuellen
Gebietsstand; Gebiete, die es nach Gebietsreformen nicht mehr gibt, bleiben ohne Fläche.

### Karte in Superset anlegen

1. **SQL → SQL Lab** oder **Datasets → + Dataset**: ein virtuelles Dataset mit den Werten und dem
   Umriss, z.B.

   ```sql
   SELECT s.year, s.region_code, g.region_name, s.value, f.umriss
   FROM regionalstatistik.stat_12411 s
   JOIN geo.regionen_flaechen f ON f.region_code = s.region_code
   JOIN geo.regionen g ON g.region_code = s.region_code
   WHERE s.table_code = '12411-01-01-4' AND s.ges IS NULL   -- Merkmale festlegen, sonst wird summiert
   ```

   Im SQL Lab: **Save → Save dataset**.
2. **Charts → + Chart → deck.gl Polygon**: *Polygon Column* `umriss`, *Polygon Encoding* `JSON`,
   *Metric* z.B. `MAX(value)`, Filter `year = 2023`. Unter *Customize* Farbschema und Legende.
   Als Hintergrund ist OpenStreetMap voreingestellt (kein Mapbox-Schlüssel nötig).
3. Für Punkte statt Flächen (z.B. Gemeinden) geht **deck.gl Scatterplot** mit `lon`/`lat`
   aus `geo.regionen`; für Länder auch die **Country Map** (Land `Germany`) mit `iso_3166_2`.

Diagramme lassen sich auf Dashboards ziehen; ein Filter auf `year` macht die Karte zur Zeitreihe.

## Tests

```bash
uv run pytest
```
