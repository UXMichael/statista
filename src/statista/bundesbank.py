"""Zeitreihen der Deutschen Bundesbank (SDMX-Webservice, ohne Anmeldung).

Beschreibung der Schnittstelle: https://statistiken.bundesbank.de/statistiken-de/hilfe-970224

Geholt werden wenige feste Datensätze als CSV mit Attributen, denn Titel, Einheit und Quelle
stehen nur dort. Eigenheiten des Servers (Stand 23.12.2026):

- ``startPeriod``/``endPeriod`` müssen zur Häufigkeit der Reihe passen (``2025-01`` bei
  Monatswerten), bei Schlüsseln nur aus Platzhaltern dagegen reine Jahre sein. Ganz ohne Schlüssel
  ignoriert der Server den Zeitraum stillschweigend.
- Ein Schlüssel darf höchstens 32 ODER-Werte haben; längere Listen gehen per POST an ``tsIdList``.
- 413 heißt: Daten werden im Hintergrund erzeugt, später erneut fragen.

Viele Immobilienpreisreihen beruhen auf Daten Dritter (bulwiengesa, vdpResearch, Hypoport);
die Quelle steht je Zeile in ``anbieter_label``.
"""

from __future__ import annotations

import csv
import gzip
import io
import os
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx

from .basis import DatasetClient, QuelleError, build_dataset, check_filters, year
from .client import FileResult

DATABASE = "bundesbank"
FORMAT = "bbkcsv"
BASE_URL = "https://api.statistiken.bundesbank.de/rest/"
ATTRIBUTION = "Quelle: Deutsche Bundesbank"
ACCEPT = "application/vnd.sdmx.data+csv;version=1.0.0"
#: Code für „keine Daten“, den der Import als solchen erkennt (wie GENESIS)
NO_DATA = 104

#: Kennbuchstabe am Ende der BBBK7-Schlüssel → amtlicher Länderschlüssel und Name
LAENDER = {
    "G": ("08", "Baden-Württemberg"), "H": ("09", "Bayern"), "I": ("11", "Berlin"), "J": ("04", "Bremen"),
    "K": ("02", "Hamburg"), "L": ("06", "Hessen"), "M": ("03", "Niedersachsen"),
    "N": ("05", "Nordrhein-Westfalen"), "O": ("07", "Rheinland-Pfalz"), "P": ("10", "Saarland"),
    "Q": ("01", "Schleswig-Holstein"), "R": ("13", "Mecklenburg-Vorpommern"), "S": ("12", "Brandenburg"),
    "T": ("15", "Sachsen-Anhalt"), "U": ("16", "Thüringen"), "V": ("14", "Sachsen"),
}
#: Auswahl aus BBBK7 (dort über 15.000 Reihen), jeweils alle Bankengruppen
LAENDER_KENNZAHLEN = {
    "OEAB01": "Kredite an Nichtbanken insgesamt",
    "OEAB05": "Kredite an inländische Nichtbanken",
    "OEAC11": "Wohnungsbaukredite an Unternehmen und Selbständige",
    "OEAF03": "Wohnungsbaukredite an unselbständige und sonstige Privatpersonen",
    "OEAI01": "Einlagen von Nichtbanken insgesamt",
    "OEAI02": "Sichteinlagen von Nichtbanken",
    "OEAI06": "Sparbriefe von Nichtbanken",
    "OEAJ01": "Einlagen inländischer Unternehmen",
    "OEAK01": "Einlagen inländischer Selbständiger",
    "OEAL01": "Einlagen unselbständiger und sonstiger Privatpersonen (einschl. Organisationen ohne Erwerbszweck)",
    "OEAM01": "Einlagen inländischer öffentlicher Haushalte",
    "OEAO06": "Spareinlagen, Bestand am Ende des Zeitraums",
}
ZINSARTEN = {"R": "Effektivzinssatz", "C": "Effektiver Jahreszinssatz einschl. Kosten",
             "REAL": "Realzinssatz", "B": "Volumen"}
GESCHAEFTE = {"N": "Neugeschäft", "O": "Bestand", "R": "Neu verhandelte Kredite"}
BEREINIGUNG = {"N": "Ursprungswerte", "Y": "kalender- und saisonbereinigt"}
FREQUENCIES = {"D": "täglich", "W": "wöchentlich", "M": "monatlich", "Q": "vierteljährlich", "A": "jährlich"}


@dataclass(frozen=True)
class Dataset:
    title: str
    flow: str
    key: str
    freq: str
    since: str
    yearly_filter: bool = False  # Zeitraum als reine Jahre angeben (Schlüssel nur aus Platzhaltern)
    ids: tuple[str, ...] = ()    # feste Liste von Reihen statt eines Schlüssels (POST)


DATASETS: dict[str, Dataset] = {
    "bankzinsen_monatlich": Dataset(
        "Zinssätze und Volumina der Banken in Deutschland für Kredite und Einlagen (MFI-Zinsstatistik)",
        "BBIM1", "M.........", "M", "2003", True),
    "immobilienpreise_quartal": Dataset(
        "Preisindizes für Wohn- und Gewerbeimmobilien, vierteljährlich", "BBDR1", "Q.......", "Q", "", True),
    "immobilienpreise_jaehrlich": Dataset(
        "Preisindizes für Wohn- und Gewerbeimmobilien, jährlich", "BBDR1", "A.......", "A", "", True),
    "aktivitaetsindex_woechentlich": Dataset(
        "Wöchentlicher Aktivitätsindex (WAI) der deutschen Realwirtschaft",
        "BBDE1", "W.DE.Y.WAI.A2N400000.A.N.R00.A", "W", ""),
    "lkw_maut_taeglich": Dataset(
        "Lkw-Maut-Fahrleistungsindex auf Autobahnen, täglich", "BBDE1", "D.DE..UC01.P2XH49800.W.C.I21.A", "D", ""),
    "bankstatistik_laender": Dataset(
        "Kredite und Einlagen der Banken nach Bundesländern, vierteljährlich", "BBBK7", "", "Q", "2002",
        ids=tuple(f"BBBK7.Q.{k}{land}" for k in LAENDER_KENNZAHLEN for land in LAENDER)),
}
_REQUIRED = {"BBK_STD_FREQ", "TIME_PERIOD", "OBS_VALUE", "BBK_ID", "BBK_UNIT", "BBK_UNIT_MULT", "BBK_TITLE"}


class InVorbereitung(httpx.TransportError):
    """413: Der Server stellt die Daten erst zusammen. Als Netzfehler wiederholt der Import den Abruf."""


class BundesbankClient(DatasetClient):
    DATABASE = DATABASE
    FORMAT = FORMAT
    label = "Bundesbank"

    def __init__(self, base_url: str = BASE_URL, *, timeout: float = 300.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        super().__init__(timeout=timeout, transport=transport,
                         headers={"Accept": ACCEPT, "Accept-Language": "de"})
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"

    @classmethod
    def from_env(cls, **kwargs: Any) -> "BundesbankClient":
        return cls(os.environ.get("BUNDESBANK_BASE_URL") or BASE_URL, **kwargs)

    def source_url(self, table: str) -> str:
        ds = DATASETS[table]
        if ds.ids:
            return f"{self.base_url}data/tsIdList"
        return f"{self.base_url}data/{ds.flow}/{ds.key}"

    def _load_catalog(self) -> list[dict[str, Any]]:
        """Feste Liste. Die Bundesbank revidiert laufend, daher gilt jeder Datensatz als heute geändert
        und wird höchstens einmal am Tag neu geholt (alle zusammen komprimiert unter 2 MB)."""
        return [{"Code": code, "Content": ds.title, "Time": f"{ds.since}–" if ds.since else None,
                 "Updated": date.today(), "ValueCount": None} for code, ds in DATASETS.items()]

    def _check(self, response: httpx.Response) -> httpx.Response:
        if response.status_code == 413:
            raise InVorbereitung("Bundesbank stellt die Daten erst zusammen", request=response.request)
        if response.status_code == 404:
            raise QuelleError(NO_DATA, "Bundesbank: keine Werte für diese Auswahl")
        return super()._check(response)

    def _reason(self, response: httpx.Response) -> str:
        try:
            body = response.json()
            return str(body.get("detail") or body["title"])[:300]
        except (ValueError, KeyError, AttributeError):
            return super()._reason(response)

    def tablefile(self, name: str, format: str = FORMAT, *, wait_for_job: bool = True,
                  **params: Any) -> FileResult:
        """Datensatz als CSV, mit gzip gepackt (Zinsen entpackt 77 MB). Filter: ``startyear``, ``endyear``."""
        name = name.lower()
        if name not in DATASETS:
            raise QuelleError(404, f"Bundesbank: unbekannter Datensatz {name!r}, möglich: {', '.join(DATASETS)}")
        ds = DATASETS[name]
        params = check_filters(self.label, params, {"startyear", "endyear"})
        query: dict[str, Any] = {}
        if "startyear" in params:
            query["startPeriod"] = _period(ds, year(params["startyear"], "startyear"), end=False)
        if "endyear" in params:
            query["endPeriod"] = _period(ds, year(params["endyear"], "endyear"), end=True)
        url = self.source_url(name)
        if ds.ids:
            response = self._check(self._http.post(url, params=query or None, json=list(ds.ids)))
        else:
            response = self._get(url, **query)
        header = response.content.split(b"\n", 1)[0].strip().decode("utf-8-sig", "replace").split(";")
        if not _REQUIRED <= set(header):
            raise QuelleError(-1, "Bundesbank: Antwort ist keine CSV mit den erwarteten Spalten")
        return FileResult(gzip.compress(response.content, mtime=0), "application/gzip", f"{name}.csv.gz")


def _period(ds: Dataset, y: int, *, end: bool) -> str:
    if ds.yearly_filter or ds.freq == "A":
        return str(y)
    last_week = date(y, 12, 28).isocalendar().week  # der 28.12. liegt immer in der letzten ISO-Woche
    first, last = {"D": ("01-01", "12-31"), "W": ("W01", f"W{last_week}"),
                   "M": ("01", "12"), "Q": ("Q1", "Q4")}[ds.freq]
    return f"{y}-{last if end else first}"


def _unit(unit: str, mult: str) -> str:
    unit = unit.strip()
    if unit.lower() in {"euro", "eur", "mio eur"}:
        return {"0": "EUR", "3": "Tsd. EUR", "6": "Mio. EUR", "9": "Mrd. EUR"}.get(mult, f"EUR (10^{mult})")
    unit = unit.replace(" = ", "=").replace(" =", "=")
    return unit if mult in {"", "0"} else f"{unit} (10^{mult})"


def _dims(table_code: str, r: dict[str, str]) -> dict[str, tuple[str, str | None]]:
    title = " ".join(r["BBK_TITLE"].split())
    dims: dict[str, tuple[str, str | None]] = {"reihe": (r["BBK_ID"], title)}
    if table_code == "bankzinsen_monatlich":
        art, geschaeft = r["BBK_IRM_DATA_TYPE"], r["BBK_IRM_BUS_COV"]
        dims |= {"zinsart": (art, ZINSARTEN.get(art)), "geschaeft": (geschaeft, GESCHAEFTE.get(geschaeft))}
    elif table_code.startswith("immobilienpreise_"):
        parts = title.split(" / ")
        dims |= {"gebiet": (r["BBK_DORE_AGS"], parts[2] if len(parts) > 2 else None),
                 "anbieter": (r["BBK_DORE_SUPPLIER"], r.get("BBK_COMM_SRC") or None)}
    elif table_code == "lkw_maut_taeglich":
        dims["bereinigung"] = (r["BBK_STD_ADJUSTMENT"], BEREINIGUNG.get(r["BBK_STD_ADJUSTMENT"]))
    return dims


def parse(content: bytes, table_code: str, *, title: str = "") -> Any:
    """CSV aus :meth:`BundesbankClient.tablefile` → Silver-Spalten wie bei Eurostat.

    Leere Werte (geheim gehalten oder nicht vorhanden) werden ausgelassen. ``value_flag`` ist der
    Status der Bundesbank, z.B. ``P`` = vorläufig.
    """
    from .silver import SilverValidationError

    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""), delimiter=";")
    missing = _REQUIRED - set(reader.fieldnames or [])
    if missing:
        raise SilverValidationError(f"Spalten fehlen: {', '.join(sorted(missing))} – keine Bundesbank-Datei?")
    rows, freqs = [], set()
    for r in reader:
        if not r["OBS_VALUE"].strip():
            continue
        freqs.add(r["BBK_STD_FREQ"])
        row = {"time": r["TIME_PERIOD"], "region": None, "value_raw": r["OBS_VALUE"],
               "unit": _unit(r["BBK_UNIT"], r["BBK_UNIT_MULT"]), "flag": r.get("OBS_STATUS") or None}
        if table_code == "bankstatistik_laender":
            key = r["BBK_ID"].rsplit(".", 1)[1]
            land = LAENDER.get(key[-1])
            # Der Name steht auch im Titel; so fällt auf, wenn die Bundesbank die Buchstaben neu vergibt
            if land is None or not r["BBK_TITLE"].strip().endswith(f"/ {land[1]}"):
                raise SilverValidationError(f"{r['BBK_ID']}: Bundesland passt nicht zum Titel {r['BBK_TITLE']!r}")
            row |= {"region": land[0], "level": ("DLAND", "Bundesländer"),
                    "dims": {"kennzahl": (key[:-1], LAENDER_KENNZAHLEN.get(key[:-1]))}}
        else:
            row["dims"] = _dims(table_code, r)
        rows.append(row)
    if len(freqs) > 1:
        raise SilverValidationError(f"Mehrere Häufigkeiten in einer Datei: {', '.join(sorted(freqs))}")
    info = DATASETS.get(table_code)
    freq = next(iter(freqs), info.freq if info else "")
    return build_dataset(rows, table_code, title or (info.title if info else "Bundesbank"),
                         (freq, FREQUENCIES.get(freq)), dict(LAENDER.values()))
