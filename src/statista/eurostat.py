"""Eurostat als Datenquelle: Katalog, Abruf und Umwandlung in Silver-Spalten.

Genutzt werden die offenen Schnittstellen unter
``https://ec.europa.eu/eurostat/api/dissemination/`` (keine Anmeldung):

- ``catalogue/toc/txt``  Inhaltsverzeichnis mit Titel, Stand, Zeitraum und Zahl der Werte
- ``sdmx/2.1/data``      Daten als SDMX-CSV (gzip), eine Zeile je Wert
- ``sdmx/2.1/codelist``  Bezeichnungen der Codes (deutsch)
- ``1.0/async``          Abholung, wenn der Server eine Anfrage in die Warteschlange stellt

Eurostat bittet darum, Anfragen nicht parallel zu stellen; das stellt der Import sicher.
Nutzung auch kommerziell mit Quellenangabe „Eurostat“, Ausnahmen siehe
https://ec.europa.eu/eurostat/help/copyright-notice
"""

from __future__ import annotations

import csv
import gzip
import io
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable

import httpx

from .client import FileResult
from .errors import GenesisError

log = logging.getLogger("statista.eurostat")

DATABASE = "eurostat"
BASE_URL = "https://ec.europa.eu/eurostat/api/dissemination/"
FORMAT = "sdmxcsv"
#: Größere Datensätze lehnt der Server ab (EXTRACTION_TOO_BIG).
MAX_VALUES = 5_000_000

#: Themen für den Import „geänderte Tabellen“; ohne Auswahl werden alle geholt.
THEMES: dict[str, tuple[str, list[str]]] = {
    "bevoelkerung": ("Bevölkerung", ["demo_pjan", "demo_gind"]),
    "arbeitsmarkt": ("Arbeitsmarkt", ["une_rt_a", "une_rt_m", "lfsi_emp_a", "lfst_r_lfu3rt"]),
    "bip": ("BIP", ["nama_10_gdp", "nama_10_pc", "nama_10r_2gdp"]),
    "preise": ("Preise", ["prc_hicp_minr"]),
    # Strom (204/205) und Gas (202/203) für Haushalte und Nicht-Haushalte, halbjährlich
    "energie": ("Energiepreise", ["nrg_pc_204", "nrg_pc_205", "nrg_pc_202", "nrg_pc_203"]),
}

#: Feste Ausschnitte für Datensätze, die als Ganzes zu groß sind (SDMX-Schlüssel, leer = alle).
#: prc_hicp_minr hat über 22 Mio. Werte. Geholt werden Index (2015=100) und Veränderung zum
#: Vorjahresmonat für Insgesamt, die 13 Abteilungen, Energie, Nahrungsmittel und Kernrate.
DATASET_KEYS: dict[str, str] = {
    "prc_hicp_minr": "M.I15+RCH_A.TOTAL+" + "+".join(f"CP{n:02d}" for n in range(1, 14))
                     + "+NRG+FOOD+TOT_X_NRG_FOOD.",
}

_PARAMS = {"startyear": "startPeriod", "endyear": "endPeriod", "timeslices": "lastNObservations"}
_CODE = re.compile(r"^[a-z][a-z0-9_$-]*$")
_META_COLUMNS = {"DATAFLOW", "LAST UPDATE"}


class EurostatError(GenesisError):
    """Eurostat hat die Anfrage abgelehnt; ``code`` ist der HTTP-Status."""


def _text(tag: str, body: bytes) -> str | None:
    m = re.search(rf"<(?:\w+:)?{tag}[^>]*>\s*([^<]*?)\s*</", body.decode("utf-8", "replace"), re.IGNORECASE)
    return m.group(1) if m else None


def parse_toc(text: str) -> list[dict[str, Any]]:
    """Inhaltsverzeichnis → ein Eintrag je Datensatz (steht dort teils unter mehreren Themen)."""
    found: dict[str, dict[str, Any]] = {}
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter="\t"):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if isinstance(v, str)}
        code = row.get("code", "").lower()
        if row.get("type") != "dataset" or not code or code in found:
            continue
        try:
            updated: date | None = datetime.strptime(row.get("last update of data", ""), "%d.%m.%Y").date()
        except ValueError:
            updated = None
        values = re.sub(r"\D", "", row.get("values", ""))
        span = "–".join(p for p in (row.get("data start"), row.get("data end")) if p)
        found[code] = {"Code": code, "Content": row.get("title") or None, "Time": span or None,
                       "Updated": updated, "ValueCount": int(values) if values else None}
    return list(found.values())


class EurostatClient:
    """Gleiche Aufrufe wie :class:`~statista.client.GenesisClient`, soweit der Import sie braucht."""

    def __init__(self, base_url: str = BASE_URL, *, language: str = "de", timeout: float = 600.0,
                 transport: httpx.BaseTransport | None = None, poll_interval: float = 10.0,
                 max_wait: float = 1800.0, sleep: Callable[[float], None] = time.sleep) -> None:
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self.language = language
        self.poll_interval = poll_interval
        self.max_wait = max_wait
        self._sleep = sleep
        self._toc: list[dict[str, Any]] | None = None
        self._stored_codelists: set[str] = set()
        self._http = httpx.Client(base_url=self.base_url, timeout=httpx.Timeout(timeout, connect=30.0),
                                  transport=transport, follow_redirects=True,
                                  headers={"User-Agent": "statista-genesis-client/0.1"})

    @classmethod
    def from_env(cls, **kwargs: Any) -> "EurostatClient":
        """Optional: ``EUROSTAT_BASE_URL`` und ``EUROSTAT_LANGUAGE`` (de, en, fr)."""
        return cls(os.environ.get("EUROSTAT_BASE_URL") or BASE_URL,
                   language=os.environ.get("EUROSTAT_LANGUAGE") or "de", **kwargs)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "EurostatClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _get(self, path: str, **params: Any) -> httpx.Response:
        response = self._http.get(path, params=params)
        # 429 und 5xx wiederholt der Import selbst, alles andere ist endgültig
        if response.is_error and response.status_code < 500 and response.status_code != 429:
            reason = _text("faultstring", response.content) or response.reason_phrase
            raise EurostatError(response.status_code, f"Eurostat: {reason}")
        response.raise_for_status()
        return response

    # -------------------------------------------------------------- katalog
    def catalog_items(self) -> list[dict[str, Any]]:
        """Alle Datensätze (eine Anfrage, je Client zwischengespeichert)."""
        if self._toc is None:
            items = parse_toc(self._get("catalogue/toc/txt", lang=self.language).content.decode("utf-8-sig"))
            if not items:
                raise EurostatError(-1, "Eurostat: Inhaltsverzeichnis enthält keine Datensätze")
            self._toc = items
        return self._toc

    def tables(self, selection: str = "*", pagelength: int = 500) -> list[dict[str, Any]]:
        prefix = selection.lower().rstrip("*")
        return [i for i in self.catalog_items() if i["Code"].startswith(prefix)][:pagelength]

    def changed_tables(self, since: date, selection: str = "") -> list[dict[str, Any]]:
        """Datensätze für den Import.

        ``selection`` nennt Themen (``bip``), Codes (``demo_pjan``) oder Muster (``nama_10*``),
        getrennt durch Komma; leer = alle Themen. Themen und Codes kommen immer mit, damit auch
        der erste Import vollständig ist (Aktuelles überspringt der Import). Muster liefern nur
        Datensätze, die seit ``since`` aktualisiert wurden.
        """
        catalog = {i["Code"]: i for i in self.catalog_items()}
        wanted: dict[str, dict[str, Any]] = {}
        for part in [p.strip().lower() for p in selection.split(",") if p.strip()] or list(THEMES):
            if "*" in part:
                hits = [i for c, i in catalog.items() if c.startswith(part.rstrip("*"))
                        and i["Updated"] and i["Updated"] >= since]
            else:
                codes = THEMES[part][1] if part in THEMES else [part]
                hits = [catalog[c] for c in codes if c in catalog]
                for code in set(codes) - catalog.keys():
                    log.warning("Eurostat: %s steht nicht im Katalog", code)
            for item in hits:
                if (item["ValueCount"] or 0) > MAX_VALUES and item["Code"] not in DATASET_KEYS:
                    log.warning("Eurostat: %s übersprungen, %d Werte sind mehr als die erlaubten %d",
                                item["Code"], item["ValueCount"], MAX_VALUES)
                    continue
                wanted[item["Code"]] = item
        return list(wanted.values())

    # ---------------------------------------------------------------- daten
    def source_url(self, table: str) -> str:
        return f"{self.base_url}sdmx/2.1/data/{table.upper()}/{DATASET_KEYS.get(table, '')}".rstrip("/")

    def tablefile(self, name: str, format: str = FORMAT, *, wait_for_job: bool = True,
                  **params: Any) -> FileResult:
        """Datensatz als gepackte SDMX-CSV. Erlaubte Filter: ``startyear``, ``endyear``, ``timeslices``."""
        name = name.lower()
        if not _CODE.match(name):
            raise EurostatError(400, f"Eurostat: ungültiger Datensatzcode {name!r}")
        params = {k: v for k, v in params.items() if v not in (None, "")}
        unknown = sorted(params.keys() - _PARAMS.keys())
        if unknown:
            raise EurostatError(400, f"Eurostat: Filter {', '.join(unknown)} gibt es nur bei GENESIS")
        if str(params.get("startyear")) == "1900":  # ganze Zeitreihe
            del params["startyear"]
        path = self.source_url(name).removeprefix(self.base_url)
        # „+“ trennt im Schlüssel mehrere Codes und muss unverändert in der Adresse stehen
        response = self._get(path, format="SDMX-CSV", compressed="true",
                             **{_PARAMS[k]: v for k, v in params.items()})
        content = self._await(response)
        ctype = "application/gzip" if content[:2] == b"\x1f\x8b" else "text/csv"
        return FileResult(content, ctype, f"{name}.csv" + (".gz" if ctype.endswith("gzip") else ""))

    def _await(self, response: httpx.Response) -> bytes:
        """Inhalt der Antwort; bei „queued“ warten, bis der Server fertig ist."""
        body = _gunzip_if_xml(response.content)
        if body.lstrip()[:1] != b"<":
            return response.content
        key = _text("id", body)
        if b"queued" not in body or not key:
            raise EurostatError(-1, f"Eurostat: {_text('faultstring', body) or 'unerwartete Antwort statt CSV'}")
        deadline = time.monotonic() + self.max_wait
        while time.monotonic() < deadline:
            status = (_text("status", _gunzip_if_xml(self._get(f"1.0/async/status/{key}").content)) or "").upper()
            if status == "AVAILABLE":
                content = self._get(f"1.0/async/data/{key}").content
                if _gunzip_if_xml(content).lstrip()[:1] == b"<":
                    raise EurostatError(-1, "Eurostat: Auftrag lieferte keine CSV")
                return content
            if status not in {"SUBMITTED", "PROCESSING"}:
                raise EurostatError(-1, f"Eurostat: Auftrag {key} endete mit {status or 'unbekanntem Status'}")
            self._sleep(self.poll_interval)
        raise EurostatError(-1, f"Eurostat: Auftrag {key} nach {self.max_wait:.0f} s nicht fertig")

    def codelist(self, code: str) -> bytes:
        return self._get(f"sdmx/2.1/codelist/ESTAT/{code.upper()}/latest", format="TSV",
                         lang=self.language).content

    def store_labels(self, store: Any, result: FileResult, throttle: Callable[[Callable[[], Any]], Any]) -> None:
        """Bezeichnungen aller Merkmale des Abrufs neben die Rohdaten legen (je Lauf einmal).

        Fehlt eine Liste, bleiben in Silver die Codes ohne Bezeichnung; der Abruf gilt trotzdem.
        """
        for dim in dimensions(read_header(result.content)):
            if dim in self._stored_codelists:
                continue
            self._stored_codelists.add(dim)
            try:
                content = throttle(lambda: self.codelist(dim))
                store.put_file(codelist_key(dim), content, "text/tab-separated-values")
            except (GenesisError, httpx.HTTPError) as exc:
                log.warning("Eurostat: Bezeichnungen zu %s nicht abrufbar: %s", dim, exc)


# ------------------------------------------------------------------- silver
def codelist_key(dimension: str) -> str:
    return f"{DATABASE}/_codelists/{dimension.lower()}.tsv"


def _gunzip_if_xml(content: bytes) -> bytes:
    """Anfang entpacken, um Fehlermeldungen (XML) von Daten zu unterscheiden."""
    if content[:2] != b"\x1f\x8b":
        return content
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as fh:
            return fh.read(4096)
    except (OSError, EOFError) as exc:
        raise EurostatError(-1, f"Eurostat: Antwort ist kein lesbares gzip ({exc})") from exc


def read_header(content: bytes) -> list[str]:
    raw: Any = io.BytesIO(content)
    if content[:2] == b"\x1f\x8b":
        raw = gzip.GzipFile(fileobj=raw)
    return next(csv.reader([raw.readline().decode("utf-8-sig")]), [])


def dimensions(header: list[str]) -> list[str]:
    """Merkmale des Datensatzes: alles zwischen den Kopfspalten und ``TIME_PERIOD``."""
    if "TIME_PERIOD" not in header:
        return []
    return [h for h in header[:header.index("TIME_PERIOD")] if h not in _META_COLUMNS]


def parse_codelist(content: bytes) -> dict[str, str]:
    rows = csv.reader(io.StringIO(content.decode("utf-8-sig")), delimiter="\t", quoting=csv.QUOTE_NONE)
    return {r[0].strip(): r[1].strip() for r in rows if len(r) >= 2}


def region_level(code: str) -> tuple[str, str]:
    """Regionalebene aus der Form des Codes; Städte, Metropolregionen u.ä. sind ``SONSTIGE``."""
    if re.match(r"^(EU|EA|EEA|EFTA)(\d|_|$)", code):
        return "AGGREGAT", "Ländergruppe"
    if re.match(r"^[A-Z]{2}[0-9A-Z]{0,3}$", code):
        level = len(code) - 2
        return f"NUTS{level}", "Staat" if level == 0 else f"NUTS {level}"
    return "SONSTIGE", "Sonstiges Gebiet"


@dataclass
class ParsedDataset:
    """Umgewandelter Datensatz, noch ohne Herkunftsspalten."""

    statistic: str
    statistic_label: str
    data: Any  # pyarrow.Table
    warnings: list[str] = field(default_factory=list)


def parse_sdmx_csv(content: bytes, table_code: str, *, title: str = "",
                   labels: Callable[[str], dict[str, str]] = lambda dim: {}) -> ParsedDataset:
    """SDMX-CSV in Silver-Spalten umwandeln, spaltenweise mit Arrow (Datensätze haben oft über 1 Mio. Zeilen)."""
    import pyarrow as pa
    import pyarrow.compute as pc
    from pyarrow import csv as pacsv

    from .silver import SilverValidationError, column_name

    header = read_header(content)
    dims = dimensions(header)
    if not dims or "OBS_VALUE" not in header:
        raise SilverValidationError("Spalten TIME_PERIOD/OBS_VALUE fehlen – keine SDMX-CSV von Eurostat?")
    if len(set(header)) != len(header):
        raise SilverValidationError("Doppelte Spaltennamen im Kopf")
    text, coded = pa.string(), pa.dictionary(pa.int32(), pa.string())
    keep = [h for h in header if h not in _META_COLUMNS]
    source: Any = pa.BufferReader(content)
    if content[:2] == b"\x1f\x8b":
        source = pa.CompressedInputStream(source, "gzip")
    try:
        raw = pacsv.read_csv(source, convert_options=pacsv.ConvertOptions(
            column_types={h: coded if h in dims else text for h in keep}, include_columns=keep,
            strings_can_be_null=False))
    except pa.ArrowInvalid as exc:
        raise SilverValidationError(f"CSV nicht lesbar: {exc}") from exc
    n = raw.num_rows
    if not n:
        raise SilverValidationError("Datei enthält keine Datenzeilen")

    def mapped(name: str, fn: Callable[[str], Any]) -> Any:
        """``fn`` je vorkommendem Code einmal ausführen statt je Zeile."""
        return pa.chunked_array([pa.array([fn(c) for c in chunk.dictionary.to_pylist()], text).take(chunk.indices)
                                 for chunk in raw[name].chunks], type=text)

    def constant(value: Any, type_: Any = text) -> Any:
        return pa.repeat(pa.scalar(value, type_), n)

    def blank_to_null(col: Any) -> Any:
        return pc.if_else(pc.equal(col, ""), pa.scalar(None, text), col)

    names: dict[str, str] = {}
    for dim in dims:
        if dim.lower() not in {"geo", "freq"}:
            names[dim] = column_name(dim)
    period, obs = raw["TIME_PERIOD"], pc.utf8_trim_whitespace(raw["OBS_VALUE"])
    numeric = pc.match_substring_regex(obs, r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
    value = pc.cast(pc.if_else(numeric, obs, pa.scalar(None, text)), pa.float64())
    year = pc.utf8_slice_codeunits(period, 0, 4)
    year = pc.cast(pc.if_else(pc.match_substring_regex(year, r"^\d{4}$"), year, pa.scalar(None, text)), pa.int32())
    freq = next((d for d in dims if d.lower() == "freq"), None)
    geo = next((d for d in dims if d.lower() == "geo"), None)
    unit = next((d for d in dims if d.lower() == "unit"), None)
    key = pc.binary_join_element_wise(period, *[mapped(d, lambda c, d=d: f"{d}={c}") for d in dims], "|")
    lookup = {d: labels(d) for d in dims}

    columns: dict[str, Any] = {
        "table_code": constant(table_code), "statistic_code": constant(table_code),
        "statistic_label": constant(title or None),
        "time_code": mapped(freq, str) if freq else constant(None),
        "time_label": mapped(freq, lookup[freq].get) if freq else constant(None),
        "time": period, "year": year,
    }
    if geo:
        columns |= {"region_level": mapped(geo, lambda c: region_level(c)[0]),
                    "region_level_label": mapped(geo, lambda c: region_level(c)[1]),
                    "region_code": mapped(geo, str), "region_label": mapped(geo, lookup[geo].get)}
    columns |= {"value_unit": mapped(unit, lambda c: lookup[unit].get(c, c)) if unit else constant(None),
                "value": value, "value_raw": raw["OBS_VALUE"],
                "value_flag": blank_to_null(raw["OBS_FLAG"]) if "OBS_FLAG" in keep else constant(None),
                "value_seq": constant(1, pa.int32()), "row_key": key}
    for dim, name in names.items():
        columns[name] = mapped(dim, str)
        columns[f"{name}_label"] = mapped(dim, lookup[dim].get)
    for extra in keep:  # weitere Angaben je Wert, z.B. CONF_STATUS
        if extra not in dims and extra not in {"TIME_PERIOD", "OBS_VALUE", "OBS_FLAG"}:
            columns[column_name(extra)] = blank_to_null(raw[extra])

    duplicates = n - pc.count_distinct(key).as_py()
    if duplicates:
        raise SilverValidationError(f"{duplicates} Zeilen mit gleicher Merkmalskombination")
    warnings = []
    unknown = pc.sum(pc.and_(pc.invert(numeric), pc.invert(pc.is_in(obs, value_set=pa.array(["", ":", "NaN"]))))).as_py()
    if unknown:
        warnings.append(f"{unknown} Werte sind keine Zahl (siehe value_raw)")
    unlabeled = [d for d in dims if not lookup[d]]
    if unlabeled:
        warnings.append(f"ohne Bezeichnungen: {', '.join(unlabeled)}")
    fields = [pa.field(name, col.type, nullable=name not in {"table_code", "row_key"})
              for name, col in columns.items()]
    return ParsedDataset(table_code, title, pa.table(list(columns.values()), schema=pa.schema(fields)), warnings)
