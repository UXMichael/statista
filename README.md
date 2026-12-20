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

## Tests

```bash
uv run pytest
```
