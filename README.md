# statista

Python-Client für die GENESIS-Webservices (REST/JSON, Version 2020) von

| Datenbank | Basis-URL |
|---|---|
| GENESIS-Online (Destatis) | `https://genesis.destatis.de/genesisWS/rest/2020/` |
| Regionaldatenbank Deutschland | `https://www.regionalstatistik.de/genesisws/rest/2020/` |

Dazu kommen Daten aus ganz Europa von [Eurostat](#eurostat-europa) sowie
[Kraftstoff-, Heizöl- und Rohölpreise](#energie--und-ölpreise),
[Strommarktdaten von SMARD](#strommarkt-smard), [Wechselkurse der EZB](#wechselkurse-ezb) und
[Zeitreihen der Bundesbank](#zinsen-immobilien-konjunktur-bundesbank).
Die Seite [Live](#live-dashboard) zeigt die aktuellen Werte direkt von den Schnittstellen.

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

- **Übersicht:** „Quellen aktualisieren“ holt je angehakter Quelle alles, was seit dem letzten
  Abruf neu ist. Der Zeitraum in Monaten zählt nur für GENESIS-Statistiken und Eurostat-Muster.
- **Quellen:** eine Karte je Quelle (gruppiert nach amtlicher Statistik, Energie, Finanzen) mit
  Beschreibung, Quellenangabe, Stand und genau den Optionen, die die Quelle kennt: GENESIS mit
  Zeitraum und Statistikcode, Eurostat mit Themen und Mustern, die kleinen Quellen mit ihrer
  Datensatzliste und ihren Filtern. Die Angaben dazu stehen in `src/statista/sources.py`.
- **Live:** aktuelle Strompreise, Strommix, Rohöl und Wechselkurse, siehe [Live-Dashboard](#live-dashboard).
- **Tabellen suchen:** Suche im zwischengespeicherten Katalog aller Quellen (Code wie `12411*`
  oder Stichwort), Detailseite, Abruf einzelner oder mehrerer Tabellen. Es erscheinen nur Filter,
  die die gewählte Quelle kennt; Treffer aus mehreren Quellen werden ohne Filter geholt.
  Gefilterte Abrufe werden als eigene Variante abgelegt (`<tabelle>.<hash>.ffcsv.zip`) und
  überschreiben den Vollabruf nicht.
- **Tabellenkatalog:** wird über „Katalog aktualisieren“ (oder einen Zeitplan) in Postgres
  (`ingest.catalog`) geladen, weil die Kataloganfragen bei beiden Servern Minuten dauern.
  Importe ergänzen ihn nebenbei. Ohne Katalog geht eine Live-Suche nach Codes.
- **Geplante Jobs:** Cron-Zeitpläne (Zeitzone `TZ`, Standard Europe/Berlin) für
  „Quellen aktualisieren“, „feste Tabellen/Datensätze“ oder „Katalog aktualisieren“. Filter
  werden nur übernommen, wenn alle gewählten Quellen sie kennen. Pausieren, sofort ausführen, löschen.
- **Übersicht / Verlauf:** laufende Aufgabe mit Fortschritt und Abbrechen-Knopf,
  Warteschlange, Läufe mit allen Tabellen, gespeicherte Daten mit Download.

Alle Aufgaben laufen nacheinander in einer Warteschlange, damit die GENESIS-Server nie
parallel belastet werden. Ein Lauf hält an, wenn auf dem Datenträger des RustFS-Volumes
weniger als `STATISTA_MIN_FREE_GB` (Standard 10) frei ist. Unter Docker Desktop ist das
der Platz der Docker-VM, nicht der von Laufwerk C:. Deshalb gibt es zusätzlich eine
Obergrenze für Rohdaten und Iceberg-Dateien zusammen, `STATISTA_MAX_STORAGE_GB` (Standard 20 GB).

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
holt trotzdem neu). Gefilterte Abrufe (nur ein Kreis, nur bestimmte Jahre) zählen dabei nicht als
Abruf der ganzen Tabelle.

**Schonend für die Server:** Anfragen laufen nacheinander mit Mindestabstand
(Destatis 1 s, Regionalstatistik 3 s) und bei Verbindungsabbrüchen oder 5xx mit
Backoff (30 s, 60 s, 120 s …). Die Kataloganfragen dauern bei Destatis teils 20 s.

Weil der Client nur S3 spricht, lässt sich RustFS jederzeit gegen MinIO, Garage oder
AWS S3 tauschen.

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
(Layout ab Postgres 18), die Daten liegen darin unter `<Version>/docker`.

## Eurostat (Europa)

Eurostat liefert vergleichbare Daten für die EU, die EFTA-Staaten und Beitrittskandidaten, ohne Anmeldung.
Der Import nutzt dieselbe Warteschlange, Ablage und Oberfläche wie die deutschen Datenbanken.

```bash
docker compose run --rm ingest ingest --databases eurostat                     # alle Themen
docker compose run --rm ingest ingest --databases eurostat --selection bip     # ein Thema
docker compose run --rm ingest ingest --databases eurostat --selection "demo_gind,nama_10*"
```

| Thema (`--selection`) | Datensätze |
|---|---|
| `bevoelkerung` | `demo_pjan` (nach Alter und Geschlecht), `demo_gind` (Bevölkerungsbilanz) |
| `arbeitsmarkt` | `une_rt_a`, `une_rt_m` (Arbeitslosigkeit jährlich/monatlich), `lfsi_emp_a` (Erwerbstätigkeit), `lfst_r_lfu3rt` (Arbeitslosenquote NUTS 2) |
| `bip` | `nama_10_gdp`, `nama_10_pc` (pro Kopf), `nama_10r_2gdp` (NUTS 2) |
| `preise` | `prc_hicp_minr` (Verbraucherpreise, monatlich, nur Ausschnitt) |
| `energie` | `nrg_pc_204`, `nrg_pc_205` (Strompreise Haushalte/Nicht-Haushalte), `nrg_pc_202`, `nrg_pc_203` (Gaspreise), halbjährlich |

- **Themen und einzelne Codes** werden immer geprüft und nur bei neuerem Stand geladen. **Muster** wie
  `nama_10*` liefern nur Datensätze, die im gewählten Zeitraum aktualisiert wurden.
- **Größe:** Eurostat liefert höchstens 5 Mio. Werte je Anfrage. Größere Datensätze überspringt der
  Import. `prc_hicp_minr` (über 22 Mio.) kommt deshalb als fester Ausschnitt: Index 2015=100 und
  Vorjahresrate für Insgesamt, die 13 Abteilungen, Energie, Nahrungsmittel und Kernrate
  (`DATASET_KEYS` in `eurostat.py`).
- **Arbeitsspeicher:** Die Übernahme nach Silver braucht grob 1,3 GB je 1 Mio. Werte (gemessen: 6 GB bei
  4,5 Mio.). Die Datensätze der Themen liegen bei höchstens gut 1 Mio.; Muster können größere treffen.
- **Filter** gibt es nur nach Jahren.
- **Großbritannien** fehlt in Datensätzen, die Eurostat seit 2021 neu erstellt oder aktualisiert hat.
- **Quellenangabe:** „Eurostat“. Die Daten dürfen auch kommerziell genutzt werden, mit einzelnen
  [Ausnahmen](https://ec.europa.eu/eurostat/help/copyright-notice).

**Silver:** je Datensatz eine Tabelle `eurostat.<code>`, mit denselben Spalten wie unten beschrieben, soweit
sie passen. `region_code` ist der Eurostat-Code (`DE`, `DE254`), `region_level` ist `NUTS0` (Staat) bis `NUTS3`,
`AGGREGAT` (EU, Euroraum) oder `SONSTIGE`. Die amtlichen deutschen Schlüssel (`09564`) und die Karten in
`geo.*` passen dazu nicht direkt. `value_flag` enthält die Eurostat-Kennzeichen, z.B. `p` = vorläufig, `e` = geschätzt.

```sql
SELECT region_label, year, value FROM iceberg.eurostat.nama_10_pc
WHERE unit = 'CP_EUR_HAB' AND na_item = 'B1GQ' AND region_level = 'NUTS0' ORDER BY year DESC, value DESC;
```

Weitere Quellen lassen sich in `src/statista/sources.py` eintragen; dort steht, was ein Client können muss.

## Energie- und Ölpreise

Zwei weitere Quellen. Beide dürfen auch **kommerziell** genutzt werden, wenn die Quelle genannt wird
(`src/statista/energie.py`). Strom- und Gaspreise kommen über das Eurostat-Thema `energie` (siehe oben).

| Datenbank | Datensatz | Inhalt | Quellenangabe |
|---|---|---|---|
| `oilbulletin` | `wob_preise` | EU Weekly Oil Bulletin: Verbraucherpreise für Euro-Super 95, Diesel, Heizöl leicht/schwer und Autogas je EU-Land (bis 2020 auch UK), EU und Euroraum, wöchentlich seit 2005, mit und ohne Steuern, in EUR je 1000 l bzw. je t | „Europäische Kommission, Weekly Oil Bulletin“ |
| `eia` | `rohoel_spot` | Rohöl-Spotpreise Brent und WTI je Handelstag seit 1986/87, US-Dollar je Barrel | „U.S. Energy Information Administration (EIA)“ |

```bash
docker compose run --rm ingest ingest --databases oilbulletin,eia
```

- **Oil Bulletin:** keine Schnittstelle. Geholt wird die Excel-Datei mit der ganzen Historie (4,5 MB);
  ihre Adresse wird bei jedem Abruf von der Bulletin-Seite gelesen. Die Datei hat keinen Änderungsstempel,
  deshalb holt der Import sie höchstens einmal am Tag neu. Filter gibt es nicht. Braucht `openpyxl`
  (Extra `energie`, im Docker-Image enthalten). Griechenland heißt wie bei Eurostat `EL`, der Euroraum `EA`.
- **EIA:** Schlüssel kostenlos unter https://www.eia.gov/opendata/register.php, in `.env` als `EIA_API_KEY`.
  Er geht im Header mit, nicht in der Adresse. Ohne ihn gilt der `DEMO_KEY` mit 10 Abrufen je Stunde;
  ein Vollabruf braucht etwa 6 (die API liefert höchstens 5.000 Zeilen je Anfrage). Filter: Jahre.
- **Nicht dabei**, weil nicht frei für kommerzielle Nutzung: Day-Ahead-Strompreise direkt von ENTSO-E
  (nicht auf deren Liste frei weiterverwendbarer Daten; über SMARD siehe unten), Tankerkönig (keine Weitergabe laut AGB) und
  Aktienkurse (alle kostenlosen Angebote nur privat/nicht-kommerziell).

**Silver:** `oilbulletin.wob_preise` und `eia.rohoel_spot` mit denselben Spalten wie bei Eurostat, zusätzlich
`produkt`/`steuern` (`MIT`, `OHNE`) bzw. `reihe` (`RBRTE` = Brent, `RWTC` = WTI). Die Oil-Bulletin-Tabelle hat
`region_code` und passt damit zu den Europakarten in `geo.europa`.

```sql
SELECT region_label, value / 1000 AS eur_je_liter FROM iceberg.oilbulletin.wob_preise
WHERE produkt = 'euro95' AND steuern = 'MIT' AND region_level = 'NUTS0'
  AND time = (SELECT max(time) FROM iceberg.oilbulletin.wob_preise) ORDER BY value DESC;
```

## Strommarkt (SMARD)

Marktdaten der Bundesnetzagentur von [SMARD.de](https://www.smard.de/), ohne Anmeldung
(`src/statista/smard.py`). Lizenz **CC BY 4.0**, Quellenangabe „Bundesnetzagentur | SMARD.de“
([Datennutzung](https://www.smard.de/home/datennutzung)).

> **Hinweis zu den Großhandelspreisen:** Laut SMARD prüft die Bundesnetzagentur die Lizenzierung
> der Großhandelspreise derzeit im Festlegungsverfahren HEDWIG und will ein neues Konzept aufstellen
> (Stand 22.12.2026). Vor einer kommerziellen Weitergabe der Preise die Seite erneut prüfen.
> Erzeugung und Verbrauch betrifft das nicht.

| Datenbank | Datensatz | Inhalt |
|---|---|---|
| `smard` | `strompreise_taeglich` | Day-Ahead-Preise, Tagesmittel, 16 Gebotszonen (DE/LU, Nachbarn, AT, BE, DK1/2, FR, IT-Nord, NL, NO2, PL, SE4, CH, SI, CZ, HU), seit 2015 bzw. 2018, EUR je MWh |
| `smard` | `strompreise_stuendlich` | dieselben Zonen je Stunde; ohne Filter nur Vorjahr und laufendes Jahr (je Reihe ein Abruf pro Woche, etwa 2 Minuten) |
| `smard` | `strommix_taeglich` | Erzeugung je Energieträger (12, Kernenergie bis 2023), Netzlast, Residuallast und Pumpspeicher-Verbrauch in Deutschland, MWh je Tag |

```bash
docker compose run --rm ingest ingest --databases smard
```

Filter: Jahre (`--startyear 2019` holt auch Stundenwerte ab 2019). **Silver:** `smard.strompreise_taeglich`,
`smard.strompreise_stuendlich` (Spalte `gebotszone`) und `smard.strommix_taeglich` (`kennzahl`, `bereich`
= `erzeugung_erneuerbar`, `erzeugung_konventionell`, `verbrauch`). Stundenwerte haben in `time` die Ortszeit
mit Abstand zu UTC (`2026-12-22T14:00+01:00`), damit die doppelte Stunde der Zeitumstellung eindeutig bleibt.

```sql
SELECT time, value AS eur_je_mwh FROM iceberg.smard.strompreise_taeglich
WHERE gebotszone = 'DE-LU' ORDER BY time DESC LIMIT 14;
```

## Live-Dashboard

Die Seite **Live** (http://localhost:8080/live) holt die aktuellen Werte direkt von den Schnittstellen,
ohne Import, und aktualisiert sich jede Minute (`src/statista/live.py`):

| Kachel | Quelle | Wie aktuell |
|---|---|---|
| Day-Ahead-Strompreis je Viertelstunde, heute und morgen, Gebotszone wählbar | SMARD | Preise für morgen ab etwa 13 Uhr |
| Strommix: Erzeugung je Energieträger, Anteil Erneuerbare, Netzlast, letzte 24 Stunden | SMARD | 1–2 Stunden Verzug |
| Rohöl Brent und WTI, letzte 90 Handelstage | EIA | einige Tage Verzug |
| Euro-Referenzkurse von 12 Währungen, letzte 30 Arbeitstage | EZB | einmal je Arbeitstag gegen 16 Uhr |

Echte Echtzeitkurse (Börsenticks für Aktien, Devisen, Öl oder den Intraday-Strommarkt) gibt es nicht frei
für kommerzielle Nutzung; dafür braucht es einen bezahlten Anbieter mit Lizenz der Handelsplätze.
Jede Kachel wird höchstens alle 10 (Strom) bzw. 30 Minuten (EZB, EIA; mit `DEMO_KEY` 2 Stunden) neu
abgerufen, egal wie viele Browser offen sind. Schlägt ein Abruf fehl, bleibt der letzte Stand mit Hinweis stehen.

## Wechselkurse (EZB)

Euro-Referenzkurse der Europäischen Zentralbank, ohne Anmeldung (`src/statista/ezb.py`). Nutzung nach der
[Weiterverwendungsregel des ESZB](https://www.ecb.europa.eu/stats/ecb_statistics/governance_and_quality_framework/html/usage_policy.en.html)
auch **kommerziell**, wenn die Quelle genannt wird („Quelle: EZB-Statistiken“) und die Werte unverändert bleiben.

| Datenbank | Datensatz | Inhalt |
|---|---|---|
| `ezb` | `eurokurse_taeglich` | Referenzkurse je Arbeitstag seit 1999, rund 30 aktuelle und 14 abgelöste Währungen |
| `ezb` | `eurokurse_monatlich` | Monatsdurchschnitte derselben Kurse |

```bash
docker compose run --rm ingest ingest --databases ezb
```

Ein Wert heißt: so viele Einheiten der Fremdwährung kostet 1 Euro (`value_unit` z.B. `USD je 1 EUR`). Tage
ohne Kurs (Feiertage) fehlen. Filter: Jahre. **Silver:** `ezb.eurokurse_taeglich` und `ezb.eurokurse_monatlich`
mit der zusätzlichen Spalte `waehrung` (ISO-Code) und `waehrung_label`.

```sql
SELECT time, value AS usd_je_euro FROM iceberg.ezb.eurokurse_taeglich
WHERE waehrung = 'USD' ORDER BY time DESC LIMIT 10;
```

**Aktienkurse** gibt es nicht: Börsen und Indexanbieter (Euronext, Cboe, Deutsche Börse, Nasdaq) verlangen für
kommerzielle Nutzung eine Lizenz, auch für Indexwerte, die die EZB veröffentlicht (Daten Dritter). Die nach
MiFID II nach 15 Minuten kostenlosen Handelsdaten dürfen nach den Bedingungen der Handelsplätze meist nicht
weitergegeben werden.

## Zinsen, Immobilien, Konjunktur (Bundesbank)

Zeitreihen der Deutschen Bundesbank über deren
[SDMX-Webservice](https://statistiken.bundesbank.de/statistiken-de/hilfe-970224?article=bundesbank-sdmx-web-service-api-991208),
ohne Anmeldung (`src/statista/bundesbank.py`). Quellenangabe „Quelle: Deutsche Bundesbank“.

| Datenbank | Datensatz | Inhalt |
|---|---|---|
| `bundesbank` | `bankzinsen_monatlich` | Zinssätze und Volumina für Kredite und Einlagen, Bestand und Neugeschäft, seit 2003 |
| `bundesbank` | `immobilienpreise_quartal`, `immobilienpreise_jaehrlich` | Preisindizes für Wohn- und Gewerbeimmobilien |
| `bundesbank` | `aktivitaetsindex_woechentlich` | Wöchentlicher Aktivitätsindex (WAI) |
| `bundesbank` | `lkw_maut_taeglich` | Lkw-Maut-Fahrleistungsindex, Ursprungswerte und bereinigt |
| `bundesbank` | `bankstatistik_laender` | 12 Kennzahlen zu Krediten und Einlagen je Bundesland, 2002 bis Ende 2024 |

```bash
docker compose run --rm ingest ingest --databases bundesbank
```

Filter: Jahre. **Silver:** `bundesbank.<datensatz>`; `reihe` ist der Zeitreihenschlüssel der Bundesbank,
`reihe_label` ihr Titel, `value_flag = 'P'` heißt vorläufig. Bankzinsen haben zusätzlich `zinsart` und `geschaeft`,
Immobilienpreise `gebiet` und `anbieter`. `bankstatistik_laender` hat stattdessen `kennzahl` und in `region_code` den
Länderschlüssel (`09` = Bayern), passend zu `geo.regionen`.

> **Zu beachten:**
> - Die Länderreihen (`BBBK7`) enden in der Schnittstelle mit dem 4. Quartal 2024 (Stand 23.12.2026).
> - Sie beruhen auf Regionalmeldungen der Banken und entsprechen nicht genau den Krediten und Einlagen der
>   Kunden, die im jeweiligen Land wohnen.
> - Viele Immobilienpreise beruhen auf Daten Dritter (bulwiengesa, vdpResearch, Hypoport; siehe `anbieter_label`).
>   Vor einer kommerziellen Weitergabe die Rechte klären.

```sql
-- Bauzinsen im Neugeschäft
SELECT time, value AS prozent FROM iceberg.bundesbank.bankzinsen_monatlich
WHERE reihe = 'BBIM1.M.DE.B.A2C.A.R.A.2250.EUR.N' ORDER BY time DESC LIMIT 12;

-- Einlagen je Bundesland für die Karte
SELECT g.region_name, b.value AS mrd_eur, f.umriss
FROM iceberg.bundesbank.bankstatistik_laender b
JOIN iceberg.geo.regionen g ON g.region_code = b.region_code AND g.region_level = b.region_level
JOIN iceberg.geo.regionen_flaechen f ON f.region_code = b.region_code AND f.region_level = b.region_level
WHERE b.kennzahl = 'OEAI01' AND b.time = '2024-Q4';
```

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
docker compose run --rm ingest silver maintain      # verdichten, alte Snapshots und verwaiste Dateien löschen
```

In der Oberfläche läuft die Übernahme nach jedem Import automatisch
(`STATISTA_SILVER_AUTO=1`, Standard) und lässt sich auf der Übersicht von Hand starten.
Danach räumt sie höchstens einmal täglich auf: Stände und nicht mehr benötigte Dateien, die älter
als `STATISTA_MAINTAIN_DAYS` (Standard 7, `0` = aus) sind, werden gelöscht.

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
Snapshot; gefilterte Abrufe (z.B. nur ein Kreis oder ein späteres
Startjahr) ersetzen nur die Zeilen mit gleichem `(table_code, row_key)`. Ältere, schon überholte Abrufe werden übersprungen.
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

### Europakarten (NUTS-Regionen)

Grenzen aus [EuroGlobalMap](https://www.mapsforeurope.org/datasets/euro-global-map) (1:1 Mio.), passend zu den
Tabellen in `eurostat.*`. Sie dürfen auch kommerziell genutzt werden, wenn auf der Karte die Quelle steht:
**© EuroGeographics 2026** ([Lizenz](https://www.mapsforeurope.org/licence)). Zugang gibt es kostenlos über
[Access Data](https://www.mapsforeurope.org/access-data).

```bash
# Weg 1: Webdienst. Schlüssel aus der E-Mail als EUROGEOGRAPHICS_TOKEN in .env eintragen (nie einchecken)
docker compose run --rm ingest geo --europa
# Weg 2: GeoPackage herunterladen und in den Ordner geodaten/ legen (ZIP muss nicht entpackt werden)
docker compose run --rm ingest geo --europa --datei /geodaten/DATEINAME.zip
```

| Tabelle | Inhalt |
|---|---|
| `geo.europa` | eine Zeile je Region der Ebenen `NUTS0` (Staaten) bis `NUTS3`, Spalten wie `geo.regionen` |
| `geo.europa_flaechen` | eine Zeile je Teilfläche mit `umriss` für die Polygonkarte |

`region_code` und `region_level` passen direkt zu den Eurostat-Tabellen. Am Ende zeigt der Befehl je
Eurostat-Tabelle, welche Regionen keine Fläche haben. Staaten ohne NUTS-Regionen (Türkei, Serbien, Ukraine …)
gibt es nur als ganzes Land auf der Ebene `NUTS0`, sofern EuroGlobalMap ihren Umriss enthält. Kleine Inseln entfallen, die Umrisse sind vereinfacht.
Überseegebiete (z.B. `FRY`) sind enthalten; für eine reine Europakarte `region_code NOT LIKE 'FRY%'` filtern.

```sql
SELECT e.region_label, e.year, e.value, f.umriss
FROM eurostat.nama_10r_2gdp e
JOIN geo.europa_flaechen f ON f.region_code = e.region_code
WHERE e.region_level = 'NUTS2' AND e.unit = 'EUR_HAB' AND e.region_code NOT LIKE 'FRY%'
```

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

### Tooltips und Marker

Ohne eigene Angaben zeigt die Polygonkarte „Centroid (Longitude and Latitude)“. Sprechende Tooltips entstehen über
die Spaltennamen, denn Superset zeigt im Tooltip den Namen der Spalte und ihren Wert:

```sql
SELECT f.umriss, e.value,
       g.region_name AS "Region",
       replace(format('%,.0f', e.value), ',', '.') || ' €' AS "BIP pro Kopf 2023"
FROM eurostat.nama_10r_2gdp e
JOIN geo.europa g ON g.region_code = e.region_code
JOIN geo.europa_flaechen f ON f.region_code = e.region_code
WHERE e.region_level = 'NUTS2' AND e.unit = 'EUR_HAB' AND e.year = 2023
```

Im Diagramm unter *Abfrage* die Spalten `Region` und `BIP pro Kopf 2023` in **Tooltip-Inhalt** (*Tooltip contents*)
ziehen; für die Farbe bleibt `MAX(value)` die Metrik. Das Feld *Customize tooltips template* leer lassen: Die Vorlage
braucht `eval`, das die Content Security Policy von Superset blockiert („Evaluating a string as JavaScript …“).

Marker sind ein eigenes Diagramm **deck.gl Scatterplot** (Streudiagramm) mit `lon`/`lat`, z.B. die Einwohner je Land:

```sql
SELECT g.lon, g.lat, g.region_name AS "Land",
       replace(format('%,.0f', e.value), ',', '.') AS "Einwohner 2025"
FROM geo.europa g JOIN eurostat.demo_gind e ON e.region_code = g.region_code
WHERE g.region_level = 'NUTS0' AND e.indic_de = 'JAN' AND e.year = 2025
```

Mindest- und Höchstradius auf denselben Wert (z.B. 6) ergibt gleich große Marker. **deck.gl Multiple Layers**
legt Flächen und Marker übereinander; jede Ebene behält ihren Tooltip.

Diagramme lassen sich auf Dashboards ziehen; ein Filter auf `year` macht die Karte zur Zeitreihe.

## Tests

```bash
uv run pytest
```
