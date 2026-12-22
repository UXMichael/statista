"""Alle Datenquellen des Imports an einer Stelle.

Eine neue Quelle braucht einen Eintrag in :data:`SOURCES` und einen Client mit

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

from . import energie, eurostat
from .client import DATABASES as GENESIS_DATABASES
from .client import GenesisClient


@dataclass(frozen=True)
class Source:
    label: str
    interval: float  # Mindestabstand zwischen zwei Anfragen in Sekunden
    fmt: str | None = None  # festes Rohformat; None = wählbar (GENESIS)


SOURCES: dict[str, Source] = {
    "destatis": Source("Destatis (GENESIS-Online)", 1.0),
    "regionalstatistik": Source("Regionalstatistik", 3.0),
    eurostat.DATABASE: Source("Eurostat (Europa)", 1.0, eurostat.FORMAT),
    energie.OilBulletinClient.DATABASE: Source("EU Weekly Oil Bulletin (Kraftstoff- und Heizölpreise)", 2.0,
                                               energie.OilBulletinClient.FORMAT),
    energie.EiaClient.DATABASE: Source("EIA (Rohöl-Spotpreise Brent/WTI)", 1.0, energie.EiaClient.FORMAT),
}


def open_client(name: str) -> Any:
    if name == eurostat.DATABASE:
        return eurostat.EurostatClient.from_env()
    if name in energie.SOURCES:
        return energie.SOURCES[name]()
    return GenesisClient.from_env(name)


__all__ = ["GENESIS_DATABASES", "SOURCES", "Source", "open_client"]
