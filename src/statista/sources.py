"""Alle Datenquellen des Imports an einer Stelle.

Eine neue Quelle braucht einen Eintrag in :data:`SOURCES` (mit Gruppe, Beschreibung, Quellenangabe
und erlaubten Filtern; daraus baut die Oberfläche ihre Formulare) und einen Client mit

- ``tablefile(name, format=…, wait_for_job=False, **filter)`` → ``FileResult``
- ``tables(selection, pagelength)`` für die Live-Suche
- ``changed_tables(since, selection)`` und ``catalog_items()`` (Listen mit ``Code``, ``Content``,
  ``Time``, ``Updated``, ``ValueCount``); ohne sie wird die Quelle wie GENESIS abgefragt
- optional ``source_url(table)`` und ``store_labels(store, result, throttle)``

sowie bei neuem Rohformat einen Zweig in ``silver.SilverLoader.load_fetch``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import bundesbank, energie, eurostat, ezb, smard
from .client import DATABASES as GENESIS_DATABASES
from .client import GenesisClient

#: Filter der GENESIS-Datenbanken für gezielte Abrufe (``data/tablefile``)
GENESIS_FILTERS = ("startyear", "endyear", "timeslices", "regionalvariable", "regionalkey",
                   "classifyingvariable1", "classifyingkey1", "classifyingvariable2", "classifyingkey2")
YEARS = ("startyear", "endyear")


@dataclass(frozen=True)
class Source:
    """Eine Datenquelle, so wie Import und Oberfläche sie brauchen.

    ``kind`` bestimmt, wie „aktualisieren“ funktioniert:

    - ``genesis``: Statistiken mit Änderungsdatum; der Zeitraum in Monaten zählt, ausgewählt
      wird über Statistik- oder Tabellencodes.
    - ``themen``: großer Katalog (Eurostat); ohne Auswahl die festen Themen, der Zeitraum zählt
      nur für Muster wie ``nama_10*``.
    - ``datensaetze``: wenige feste Datensätze; der Zeitraum spielt keine Rolle, geholt wird,
      was neuer ist als der letzte Abruf.
    """

    label: str
    interval: float  # Mindestabstand zwischen zwei Anfragen in Sekunden
    fmt: str | None = None  # festes Rohformat; None = wählbar (GENESIS)
    kind: str = "datensaetze"
    group: str = ""
    description: str = ""
    attribution: str = ""
    link: str = ""
    filters: tuple[str, ...] = ()  # erlaubte Filter für gezielte Abrufe
    selection_hint: str = ""  # was im Auswahlfeld geht; leer = kein Auswahlfeld

    @property
    def uses_period(self) -> bool:
        return self.kind in {"genesis", "themen"}


GROUPS = ("Amtliche Statistik", "Energie", "Finanzen")

SOURCES: dict[str, Source] = {
    "destatis": Source(
        "Destatis (GENESIS-Online)", 1.0, kind="genesis", group="Amtliche Statistik",
        description="Statistisches Bundesamt: Bundesergebnisse aller amtlichen Statistiken.",
        attribution="Quelle: Statistisches Bundesamt (Destatis)", link="https://www-genesis.destatis.de/",
        filters=GENESIS_FILTERS, selection_hint="Statistik- oder Tabellencode, z.B. 12411*"),
    "regionalstatistik": Source(
        "Regionalstatistik", 3.0, kind="genesis", group="Amtliche Statistik",
        description="Regionaldatenbank Deutschland: Ergebnisse bis auf Kreise und Gemeinden.",
        attribution="Quelle: Statistische Ämter des Bundes und der Länder", link="https://www.regionalstatistik.de/",
        filters=GENESIS_FILTERS, selection_hint="Statistik- oder Tabellencode, z.B. 12411*"),
    eurostat.DATABASE: Source(
        "Eurostat (Europa)", 1.0, eurostat.FORMAT, kind="themen", group="Amtliche Statistik",
        description="Vergleichbare Daten für EU, EFTA und Beitrittskandidaten, bis auf NUTS-Regionen.",
        attribution="Quelle: Eurostat", link="https://ec.europa.eu/eurostat/databrowser/",
        filters=(*YEARS, "timeslices"), selection_hint="Themen, Codes wie demo_pjan oder Muster wie nama_10*"),
    energie.OilBulletinClient.DATABASE: Source(
        "EU Weekly Oil Bulletin", 2.0, energie.OilBulletinClient.FORMAT, group="Energie",
        description="Verbraucherpreise für Benzin, Diesel, Heizöl und Autogas je EU-Land, wöchentlich seit 2005.",
        attribution=energie.ATTRIBUTION[energie.OilBulletinClient.DATABASE], link=energie.OilBulletinClient.PAGE_URL),
    energie.EiaClient.DATABASE: Source(
        "EIA Rohölpreise", 1.0, energie.EiaClient.FORMAT, group="Energie",
        description="Spotpreise Brent und WTI je Handelstag seit 1986/87 (Schlüssel in EIA_API_KEY).",
        attribution=energie.ATTRIBUTION[energie.EiaClient.DATABASE], link="https://www.eia.gov/opendata/",
        filters=YEARS),
    smard.DATABASE: Source(
        "SMARD Strommarkt", 0.5, smard.FORMAT, group="Energie",
        description="Bundesnetzagentur: Day-Ahead-Strompreise von 16 Gebotszonen, Stromerzeugung je Energieträger "
                    "und Verbrauch in Deutschland. " + smard.LICENSE_NOTE,
        attribution=smard.ATTRIBUTION, link="https://www.smard.de/", filters=YEARS),
    ezb.DATABASE: Source(
        "EZB Wechselkurse", 1.0, ezb.FORMAT, group="Finanzen",
        description="Euro-Referenzkurse von rund 30 Währungen, täglich und als Monatsdurchschnitt seit 1999.",
        attribution=ezb.ATTRIBUTION, link="https://data.ecb.europa.eu/", filters=YEARS),
    bundesbank.DATABASE: Source(
        "Deutsche Bundesbank", 1.0, bundesbank.FORMAT, group="Finanzen",
        description="Bankzinsen, Immobilienpreise, Wochenaktivitätsindex, Lkw-Maut sowie Kredite und Einlagen je "
                    "Bundesland (diese in der Schnittstelle nur bis Ende 2024). Immobilienpreise beruhen teils auf "
                    "Daten Dritter.",
        attribution=bundesbank.ATTRIBUTION, link="https://statistiken.bundesbank.de/", filters=YEARS),
}


def grouped() -> list[tuple[str, list[tuple[str, Source]]]]:
    """Quellen nach Gruppen, in der Reihenfolge von :data:`GROUPS`."""
    return [(g, [(name, s) for name, s in SOURCES.items() if s.group == g]) for g in GROUPS]


def open_client(name: str) -> Any:
    if name == eurostat.DATABASE:
        return eurostat.EurostatClient.from_env()
    if name == smard.DATABASE:
        return smard.SmardClient.from_env()
    if name == ezb.DATABASE:
        return ezb.EzbClient.from_env()
    if name == bundesbank.DATABASE:
        return bundesbank.BundesbankClient.from_env()
    if name in energie.SOURCES:
        return energie.SOURCES[name]()
    return GenesisClient.from_env(name)


__all__ = ["GENESIS_DATABASES", "GENESIS_FILTERS", "GROUPS", "SOURCES", "Source", "grouped", "open_client"]
