"""Katalog aller Methoden der GENESIS-RESTful/JSON-API (Version 2020).

Quelle: GENESIS-Anwenderdokumentation "Webservice/API", Version 5.1 (01.06.2026).
Alle Methoden werden per POST aufgerufen; Zugangsdaten stehen im HTTP-Header,
alle anderen Parameter als ``application/x-www-form-urlencoded`` im Body.
"""

from __future__ import annotations

_SELECTION = ("name", "area")
_FILTERS = (
    "contents",
    "startyear",
    "endyear",
    "timeslices",
    "regionalvariable",
    "regionalkey",
    *(f"classifying{kind}{i}" for i in range(1, 6) for kind in ("variable", "key")),
)
_TS_FILTERS = (
    *_FILTERS[:6],
    "regionalcode",
    *(
        f"classifying{kind}{i}"
        for i in range(1, 4)
        for kind in ("variable", "key", "keycode")
    ),
)
_CHART = ("charttype", "drawpoints", "zoom", "focus", "tops")
_MAP = ("maptype", "classes", "classification", "zoom")
_CUBE = ("values", "metadata", "additionals", *_FILTERS[1:6], *_FILTERS[6:12])
_LIST = ("selection", "area", "pagelength")
_SORTED = ("searchcriterion", "sortcriterion")

#: (service, method) -> erlaubte Parameter (ohne username/password/language)
ENDPOINTS: dict[tuple[str, str], tuple[str, ...]] = {
    ("helloworld", "whoami"): (),
    ("helloworld", "logincheck"): (),
    ("find", "find"): ("term", "category", "pagelength"),
    # Catalogue
    ("catalogue", "cubes"): _LIST,
    ("catalogue", "cubes2statistic"): ("name", *_LIST),
    ("catalogue", "cubes2variable"): ("name", *_LIST),
    ("catalogue", "jobs"): (*_LIST, *_SORTED, "type"),
    ("catalogue", "modifieddata"): ("selection", "type", "date", "pagelength"),
    ("catalogue", "qualitysigns"): (),
    ("catalogue", "results"): _LIST,
    ("catalogue", "statistics"): ("selection", "pagelength", *_SORTED),
    ("catalogue", "statistics2variable"): ("name", *_LIST, *_SORTED),
    ("catalogue", "tables"): (*_LIST, *_SORTED),
    ("catalogue", "tables2statistic"): ("name", *_LIST),
    ("catalogue", "tables2variable"): ("name", *_LIST),
    ("catalogue", "terms"): ("selection", "pagelength"),
    ("catalogue", "timeseries"): _LIST,
    ("catalogue", "timeseries2statistic"): ("name", *_LIST),
    ("catalogue", "timeseries2variable"): ("name", *_LIST),
    ("catalogue", "values"): (*_LIST, *_SORTED),
    ("catalogue", "values2variable"): ("name", *_LIST, *_SORTED),
    ("catalogue", "variables"): (*_LIST, *_SORTED, "type"),
    ("catalogue", "variables2statistic"): ("name", *_LIST, *_SORTED, "type"),
    # Data
    ("data", "chart2result"): (*_SELECTION, *_CHART, "format"),
    ("data", "chart2table"): (*_SELECTION, *_CHART, *_FILTERS[1:12], "format", "stand"),
    ("data", "chart2timeseries"): (*_SELECTION, *_CHART, *_FILTERS[:12], "format", "stand"),
    ("data", "cube"): (*_SELECTION, *_CUBE, "stand"),
    ("data", "cubefile"): (*_SELECTION, *_CUBE, "format", "stand"),
    ("data", "map2result"): (*_SELECTION, *_MAP, "format"),
    ("data", "map2table"): (*_SELECTION, *_MAP, *_FILTERS[1:12], "format", "stand"),
    ("data", "map2timeseries"): (*_SELECTION, *_MAP, *_FILTERS[:12], "format", "stand"),
    ("data", "result"): (*_SELECTION, "compress"),
    ("data", "resultfile"): (*_SELECTION, "compress", "format"),
    ("data", "table"): (
        *_SELECTION, "structureinformation", "compress", "transpose", *_FILTERS, "job", "stand",
    ),
    ("data", "tablefile"): (
        *_SELECTION, "compress", "transpose", *_FILTERS, "format", "job", "stand",
    ),
    ("data", "timeseries"): (
        *_SELECTION, "compress", "transpose", *_TS_FILTERS, "job", "stand",
    ),
    ("data", "timeseriesfile"): (
        *_SELECTION, "compress", "transpose", *_TS_FILTERS, "format", "job", "stand",
    ),
    # Metadata
    ("metadata", "cube"): _SELECTION,
    ("metadata", "statistic"): _SELECTION,
    ("metadata", "table"): _SELECTION,
    ("metadata", "timeseries"): _SELECTION,
    ("metadata", "value"): _SELECTION,
    ("metadata", "variable"): _SELECTION,
    # Profile
    ("profile", "password"): ("new", "repeat"),
    ("profile", "removeResult"): _SELECTION,
}

#: Methoden, die eine Datei (CSV/ZIP/XLSX/PNG …) statt JSON liefern.
FILE_METHODS = frozenset(
    m for (s, m) in ENDPOINTS if s == "data" and (m.endswith("file") or m.startswith(("chart2", "map2")))
)
