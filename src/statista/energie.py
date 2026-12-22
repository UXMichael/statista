"""Energie- und Ölpreise: EU Weekly Oil Bulletin und Rohöl-Spotpreise der EIA.

Beide Quellen dürfen auch kommerziell genutzt werden, wenn die Quelle genannt wird:

- **Weekly Oil Bulletin** der EU-Kommission: Verbraucherpreise für Benzin, Diesel, Heizöl,
  schweres Heizöl und Autogas je EU-Land, wöchentlich seit 2005, mit und ohne Steuern.
  Wiederverwendung nach Beschluss 2011/833/EU; in der Datei selbst: „Reproduction is
  authorised provided the source is acknowledged. © European Commission“.
  Es gibt keine Schnittstelle, nur die Excel-Datei mit der ganzen Historie. Ihre Adresse
  ändert sich bei jeder Ausgabe und wird deshalb jedes Mal von der Seite gelesen.
- **EIA** (U.S. Energy Information Administration): Brent und WTI, Spotpreis je Handelstag
  seit 1986/87. Daten einer US-Bundesbehörde sind gemeinfrei. Der Schlüssel ist kostenlos
  (https://www.eia.gov/opendata/register.php) und steht in ``EIA_API_KEY``; ohne ihn wird
  der stark begrenzte ``DEMO_KEY`` benutzt. Er geht im Header mit, nie in der Adresse.

Die Clients haben dieselben Aufrufe wie :class:`~statista.eurostat.EurostatClient`, soweit
der Import sie braucht; :func:`parse` wandelt die Rohdateien in dieselben Silver-Spalten
wie bei Eurostat um.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
from datetime import date, datetime
from typing import Any, Callable

import httpx

from .client import FileResult
from .errors import GenesisError

log = logging.getLogger("statista.energie")

#: Die Firewall der EIA (Akamai) weist manche Kennungen mit 403 ab, darunter die des
#: GENESIS-Clients und „statista/0.1“; diese nahm sie im Test (22.12.2026) an.
USER_AGENT = f"statista-energie/0.1 python-httpx/{httpx.__version__}"


class EnergieError(GenesisError):
    """Quelle hat die Anfrage abgelehnt oder etwas Unerwartetes geliefert."""


def _check_filters(source: str, params: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    params = {k: v for k, v in params.items() if v not in (None, "")}
    if str(params.get("startyear")) == "1900":  # ganze Zeitreihe
        del params["startyear"]
    unknown = sorted(params.keys() - allowed)
    if unknown:
        raise EnergieError(400, f"{source}: Filter {', '.join(unknown)} gibt es hier nicht")
    return params


def _year(value: Any, name: str) -> int:
    try:
        return int(str(value))
    except ValueError:
        raise EnergieError(400, f"{name} muss eine Jahreszahl sein, nicht {value!r}") from None


class _Client:
    """Gemeinsames Gerüst: HTTP-Client, Katalog aus festen Einträgen, Live-Suche."""

    base_url: str
    label = ""

    def __init__(self, *, timeout: float, transport: httpx.BaseTransport | None,
                 headers: dict[str, str] | None = None) -> None:
        self._http = httpx.Client(timeout=httpx.Timeout(timeout, connect=30.0), transport=transport,
                                  follow_redirects=True, headers={"User-Agent": USER_AGENT, **(headers or {})})
        self._catalog: list[dict[str, Any]] | None = None

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    #: 429 wiederholen? Bei einem Stundenlimit (EIA) hilft Warten innerhalb des Laufs nicht.
    retry_rate_limit = True

    def _get(self, url: str, **params: Any) -> httpx.Response:
        response = self._http.get(url, params=params or None)
        # 5xx und ggf. 429 wiederholt der Import selbst, alles andere ist endgültig
        retryable = response.status_code >= 500 or (response.status_code == 429 and self.retry_rate_limit)
        if response.is_error and not retryable:
            raise EnergieError(response.status_code, f"{self.label}: {self._reason(response)}")
        response.raise_for_status()
        return response

    def _reason(self, response: httpx.Response) -> str:
        return f"HTTP {response.status_code} {response.reason_phrase}"

    def _load_catalog(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def catalog_items(self) -> list[dict[str, Any]]:
        if self._catalog is None:
            self._catalog = self._load_catalog()
        return self._catalog

    def tables(self, selection: str = "*", pagelength: int = 500) -> list[dict[str, Any]]:
        prefix = selection.lower().rstrip("*")
        return [i for i in self.catalog_items() if i["Code"].startswith(prefix)][:pagelength]

    def changed_tables(self, since: date, selection: str = "") -> list[dict[str, Any]]:
        """Alle Datensätze (es sind nur wenige); ``selection`` filtert nach Code oder Muster."""
        parts = [p.strip().lower() for p in selection.split(",") if p.strip()]
        return [i for i in self.catalog_items()
                if not parts or any(i["Code"].startswith(p.rstrip("*")) if "*" in p else i["Code"] == p
                                    for p in parts)]


# ------------------------------------------------------------ weekly oil bulletin
class OilBulletinClient(_Client):
    DATABASE = "oilbulletin"
    FORMAT = "xlsx"
    PAGE_URL = "https://energy.ec.europa.eu/data-and-analysis/weekly-oil-bulletin_en"
    TABLE = "wob_preise"
    label = "Weekly Oil Bulletin"

    def __init__(self, page_url: str = PAGE_URL, *, timeout: float = 300.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        super().__init__(timeout=timeout, transport=transport)
        self.base_url = self.page_url = page_url

    @classmethod
    def from_env(cls, **kwargs: Any) -> "OilBulletinClient":
        return cls(os.environ.get("OILBULLETIN_PAGE_URL") or cls.PAGE_URL, **kwargs)

    def history_url(self) -> str:
        """Adresse der Excel-Datei mit der ganzen Historie, gelesen von der Bulletin-Seite."""
        page = self._get(self.page_url).text
        for href in re.findall(r'href="([^"]+)"', page):
            if "prices_history" in href.lower() and ".xls" in href.lower():
                return str(httpx.URL(self.page_url).join(href.replace("&amp;", "&")))
        raise EnergieError(-1, "Weekly Oil Bulletin: Link zur Historie (Prices History) nicht auf der Seite gefunden")

    def _load_catalog(self) -> list[dict[str, Any]]:
        # Die Datei hat keinen Änderungsstempel; „heute“ heißt: höchstens einmal am Tag neu holen.
        return [{"Code": self.TABLE, "Content": "Weekly Oil Bulletin: Verbraucherpreise für Mineralölprodukte "
                 "je EU-Land, mit und ohne Steuern (wöchentlich)", "Time": "2005–", "Updated": date.today(),
                 "ValueCount": None}]

    def source_url(self, table: str) -> str:
        return self.page_url

    def tablefile(self, name: str, format: str = FORMAT, *, wait_for_job: bool = True,
                  **params: Any) -> FileResult:
        if name.lower() != self.TABLE:
            raise EnergieError(404, f"Weekly Oil Bulletin: unbekannter Datensatz {name!r}, es gibt nur {self.TABLE}")
        _check_filters(self.label, params, set())
        content = self._get(self.history_url()).content
        if content[:2] != b"PK":
            raise EnergieError(-1, "Weekly Oil Bulletin: Download ist keine Excel-Datei")
        return FileResult(content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          f"{self.TABLE}.xlsx")


#: Blätter mit Preisen → Code und Bezeichnung der Steuerangabe
WOB_SHEETS = {"Prices with taxes": ("MIT", "mit Steuern und Abgaben"),
              "Prices wo taxes": ("OHNE", "ohne Steuern und Abgaben")}
WOB_PRODUCTS = {
    "euro95": "Euro-Super 95 (Tankstelle)",
    "diesel": "Dieselkraftstoff (Tankstelle)",
    "heating_oil": "Heizöl leicht (Lieferung 2.000–5.000 l)",
    "fuel_oil_1": "Heizöl schwer, Schwefel ≤ 1 %",
    "fuel_oil_2": "Heizöl schwer, Schwefel > 1 %",
    "lpg": "Autogas (LPG)",
}
#: Ländercodes der Datei → Eurostat-Codes (Griechenland ist dort EL, der Euroraum EA)
WOB_REGIONS = {"GR": "EL", "EUR": "EA"}
REGION_LABELS = {
    "AT": "Österreich", "BE": "Belgien", "BG": "Bulgarien", "CY": "Zypern", "CZ": "Tschechien",
    "DE": "Deutschland", "DK": "Dänemark", "EE": "Estland", "EL": "Griechenland", "ES": "Spanien",
    "FI": "Finnland", "FR": "Frankreich", "HR": "Kroatien", "HU": "Ungarn", "IE": "Irland", "IT": "Italien",
    "LT": "Litauen", "LU": "Luxemburg", "LV": "Lettland", "MT": "Malta", "NL": "Niederlande", "PL": "Polen",
    "PT": "Portugal", "RO": "Rumänien", "SE": "Schweden", "SI": "Slowenien", "SK": "Slowakei",
    "UK": "Vereinigtes Königreich", "EU": "Europäische Union (jeweiliger Gebietsstand)", "EA": "Euroraum",
}
_WOB_HEADER = re.compile(r"^([A-Z]+)_price_(?:with|wo)_tax_(.+)$")


def parse_oil_bulletin(content: bytes) -> list[dict[str, Any]]:
    """Excel-Datei der Historie → eine Zeile je Woche, Land, Produkt und Steuerangabe."""
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - Hinweis auf das Extra
        raise EnergieError(-1, "Für das Weekly Oil Bulletin fehlt openpyxl (uv sync --extra energie)") from exc

    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - kaputte oder falsche Datei
        raise ValueError(f"Excel-Datei nicht lesbar: {exc}") from exc
    rows: list[dict[str, Any]] = []
    try:
        for sheet, (tax, tax_label) in WOB_SHEETS.items():
            if sheet not in wb.sheetnames:
                raise ValueError(f"Blatt {sheet!r} fehlt – hat sich der Aufbau der Datei geändert?")
            it = wb[sheet].iter_rows(values_only=True)
            header, _, units = next(it, ()), next(it, ()), next(it, ())
            columns = []
            for i, name in enumerate(header):
                m = _WOB_HEADER.match(str(name or ""))
                if m:
                    region = WOB_REGIONS.get(m.group(1), m.group(1))
                    unit = "EUR je t" if str(units[i] if i < len(units) else "").strip() == "t" else "EUR je 1000 l"
                    columns.append((i, region, m.group(2).lower(), unit))
            if not columns:
                raise ValueError(f"Blatt {sheet!r}: keine Preisspalten (AT_price_…) im Kopf gefunden")
            for row in it:
                day = row[0] if row else None
                if not isinstance(day, datetime):
                    continue  # Leerzeilen und Anmerkungen am Ende
                for i, region, product, unit in columns:
                    raw = row[i] if i < len(row) else None
                    if raw is None or raw == "":
                        continue  # Land/Produkt in dieser Woche nicht gemeldet
                    rows.append({"time": day.date().isoformat(), "region": region, "value_raw": raw, "unit": unit,
                                 "dims": {"produkt": (product, WOB_PRODUCTS.get(product)),
                                          "steuern": (tax, tax_label)}})
    finally:
        wb.close()
    return rows


# --------------------------------------------------------------------------- eia
class EiaClient(_Client):
    DATABASE = "eia"
    FORMAT = "eiajson"
    BASE_URL = "https://api.eia.gov/v2/"
    ROUTE = "petroleum/pri/spt"
    PAGE = 5000  # mehr Zeilen liefert die API je Anfrage nicht
    #: Datensatz → (Bezeichnung, Häufigkeit, Reihen)
    DATASETS: dict[str, tuple[str, str, dict[str, str]]] = {
        "rohoel_spot": ("Rohöl-Spotpreise Brent und WTI (täglich, US-Dollar je Barrel)", "daily",
                        {"RBRTE": "Brent (Nordsee), Spotpreis FOB", "RWTC": "WTI (Cushing, Oklahoma), Spotpreis FOB"}),
    }
    label = "EIA"
    retry_rate_limit = False

    def __init__(self, base_url: str = BASE_URL, *, api_key: str | None = None, timeout: float = 120.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not api_key:
            log.warning("EIA: kein EIA_API_KEY gesetzt, nehme DEMO_KEY (wenige Abrufe je Stunde)")
        self.demo_key = not api_key
        super().__init__(timeout=timeout, transport=transport, headers={"X-Api-Key": api_key or "DEMO_KEY"})
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"

    def _reason(self, response: httpx.Response) -> str:
        """Firewall, Abruflimit und Schlüsselfehler unterscheiden (alle kommen als 4xx)."""
        status = f"HTTP {response.status_code}"
        try:
            error = response.json().get("error") or {}
        except ValueError:
            error = {}
        code = str(error.get("code") if isinstance(error, dict) else error)
        if response.status_code == 429 or "RATE_LIMIT" in code or response.headers.get("x-ratelimit-remaining") == "0":
            return (f"{status}, Abruflimit des Schlüssels erreicht. Später erneut versuchen"
                    + (" oder einen eigenen Schlüssel als EIA_API_KEY eintragen" if self.demo_key else ""))
        if "API_KEY" in code:
            return f"{status}, Schlüssel ungültig oder fehlt ({code}). EIA_API_KEY prüfen"
        if b"Access Denied" in response.content[:500]:
            return (f"{status}, von der Firewall der EIA abgewiesen (nicht der Schlüssel). Wahrscheinlich wird "
                    f"die Kennung „{response.request.headers.get('User-Agent')}“ gesperrt, siehe USER_AGENT in energie.py")
        return f"{status} {response.reason_phrase}"

    @classmethod
    def from_env(cls, **kwargs: Any) -> "EiaClient":
        return cls(os.environ.get("EIA_BASE_URL") or cls.BASE_URL, api_key=os.environ.get("EIA_API_KEY"), **kwargs)

    def _load_catalog(self) -> list[dict[str, Any]]:
        meta = self._get(f"{self.base_url}{self.ROUTE}/").json().get("response", {})
        end = _parse_period(str(meta.get("endPeriod") or ""))
        return [{"Code": code, "Content": title, "Time": f"{str(meta.get('startPeriod') or '')[:4]}–{str(end or '')[:4]}",
                 "Updated": end, "ValueCount": None} for code, (title, _, _) in self.DATASETS.items()]

    def source_url(self, table: str) -> str:
        return f"{self.base_url}{self.ROUTE}/data/"

    def tablefile(self, name: str, format: str = FORMAT, *, wait_for_job: bool = True,
                  **params: Any) -> FileResult:
        """Alle Seiten eines Datensatzes als eine JSON-Datei. Filter: ``startyear``, ``endyear``."""
        name = name.lower()
        if name not in self.DATASETS:
            raise EnergieError(404, f"EIA: unbekannter Datensatz {name!r}, möglich: {', '.join(self.DATASETS)}")
        params = _check_filters(self.label, params, {"startyear", "endyear"})
        title, frequency, series = self.DATASETS[name]
        query: dict[str, Any] = {"frequency": frequency, "data[0]": "value", "facets[series][]": list(series),
                                 "sort[0][column]": "period", "sort[0][direction]": "asc",
                                 "sort[1][column]": "series", "sort[1][direction]": "asc", "length": self.PAGE}
        if "startyear" in params:
            query["start"] = f"{_year(params['startyear'], 'startyear')}-01-01"
        if "endyear" in params:
            query["end"] = f"{_year(params['endyear'], 'endyear')}-12-31"
        data: list[dict[str, Any]] = []
        total = None
        while total is None or len(data) < total:
            body = self._get(self.source_url(name), offset=len(data), **query).json()
            response = body.get("response") or {}
            if "error" in body or "data" not in response:
                raise EnergieError(-1, f"EIA: {body.get('error') or 'Antwort ohne Daten'}")
            page = response["data"]
            total = int(response.get("total") or 0)
            if not page:
                break
            data.extend(page)
        if len(data) != total:
            raise EnergieError(-1, f"EIA: {len(data)} statt {total} Zeilen erhalten")
        out = {"source": self.source_url(name), "dataset": name, "title": title, "frequency": frequency,
               "series": series, "data": data}
        return FileResult(json.dumps(out, ensure_ascii=False).encode(), "application/json", f"{name}.json")


def _parse_period(value: str) -> date | None:
    for fmt, length in (("%Y-%m-%d", 10), ("%Y-%m", 7), ("%Y", 4)):
        try:
            return datetime.strptime(value[:length], fmt).date()
        except ValueError:
            continue
    return None


EIA_UNITS = {"$/BBL": "US-Dollar je Barrel", "$/GAL": "US-Dollar je Gallone", "$/MMBTU": "US-Dollar je MMBtu"}
EIA_FREQ = {"daily": ("D", "täglich"), "weekly": ("W", "wöchentlich"), "monthly": ("M", "monatlich"),
            "annual": ("A", "jährlich")}


def parse_eia(content: bytes) -> tuple[str, list[dict[str, Any]], tuple[str, str]]:
    """JSON aus :meth:`EiaClient.tablefile` → Titel, Zeilen, Häufigkeit."""
    try:
        body = json.loads(content)
        series: dict[str, str] = body["series"]
        data = body["data"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"keine EIA-Datei aus dem Import ({exc})") from exc
    rows = [{"time": str(r.get("period")), "region": None, "value_raw": r.get("value"),
             "unit": EIA_UNITS.get(str(r.get("units")), r.get("units")),
             "dims": {"reihe": (str(r.get("series")), series.get(str(r.get("series"))) or r.get("series-description"))}}
            for r in data]
    return body.get("title") or "", rows, EIA_FREQ.get(body.get("frequency"), (body.get("frequency"), None))


# ------------------------------------------------------------------------ silver
def parse(fmt: str, content: bytes, table_code: str, *, title: str = "") -> Any:
    """Rohdatei → :class:`~statista.eurostat.ParsedDataset` mit denselben Spalten wie Eurostat."""
    if fmt == OilBulletinClient.FORMAT:
        return build_dataset(parse_oil_bulletin(content), table_code, title or "Weekly Oil Bulletin",
                             ("W", "wöchentlich"))
    if fmt == EiaClient.FORMAT:
        file_title, rows, freq = parse_eia(content)
        return build_dataset(rows, table_code, title or file_title, freq)
    raise ValueError(f"unbekanntes Format {fmt!r}")


def build_dataset(rows: list[dict[str, Any]], table_code: str, title: str, freq: tuple[str, str | None]) -> Any:
    """Zeilen (``time``, ``region``, ``value_raw``, ``unit``, ``dims``) in Silver-Spalten umwandeln."""
    import pyarrow as pa

    from .eurostat import ParsedDataset, region_level
    from .silver import SilverValidationError, column_name

    if not rows:
        raise SilverValidationError("Datei enthält keine Werte")
    dims = list(rows[0]["dims"])
    has_region = any(r["region"] for r in rows)
    cols: dict[str, list[Any]] = {k: [] for k in ("time", "year", "value", "value_raw", "value_unit", "row_key")}
    if has_region:
        cols |= {"region_level": [], "region_level_label": [], "region_code": [], "region_label": []}
    names = {d: column_name(d) for d in dims}
    for name in names.values():
        cols[name], cols[f"{name}_label"] = [], []
    odd = 0
    for r in rows:
        raw = r["value_raw"]
        value: float | None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            value = float(raw)
        else:
            text = str(raw or "").strip()
            try:
                value = float(text) if text else None
            except ValueError:
                value, odd = None, odd + 1
        cols["time"].append(r["time"])
        cols["year"].append(int(r["time"][:4]) if r["time"][:4].isdigit() else None)
        cols["value"].append(value)
        cols["value_raw"].append(None if raw is None else str(raw))
        cols["value_unit"].append(r["unit"])
        if has_region:
            level, level_label = region_level(r["region"])
            cols["region_level"].append(level)
            cols["region_level_label"].append(level_label)
            cols["region_code"].append(r["region"])
            cols["region_label"].append(REGION_LABELS.get(r["region"]))
        for d, name in names.items():
            code, label = r["dims"][d]
            cols[name].append(code)
            cols[f"{name}_label"].append(label)
        key = [r["time"]] + ([f"geo={r['region']}"] if has_region else []) + [f"{d}={r['dims'][d][0]}" for d in dims]
        cols["row_key"].append("|".join(key))
    n = len(rows)
    duplicates = n - len(set(cols["row_key"]))
    if duplicates:
        raise SilverValidationError(f"{duplicates} Zeilen mit gleicher Merkmalskombination")
    text, int32 = pa.string(), pa.int32()
    columns: dict[str, Any] = {
        "table_code": pa.array([table_code] * n, text), "statistic_code": pa.array([table_code] * n, text),
        "statistic_label": pa.array([title or None] * n, text),
        "time_code": pa.array([freq[0]] * n, text), "time_label": pa.array([freq[1]] * n, text),
        "time": pa.array(cols["time"], text), "year": pa.array(cols["year"], int32),
    }
    if has_region:
        columns |= {k: pa.array(cols[k], text)
                    for k in ("region_level", "region_level_label", "region_code", "region_label")}
    columns |= {"value_unit": pa.array(cols["value_unit"], text), "value": pa.array(cols["value"], pa.float64()),
                "value_raw": pa.array(cols["value_raw"], text), "value_flag": pa.nulls(n, text),
                "value_seq": pa.array([1] * n, int32), "row_key": pa.array(cols["row_key"], text)}
    for name in names.values():
        columns[name] = pa.array(cols[name], text)
        columns[f"{name}_label"] = pa.array(cols[f"{name}_label"], text)
    warnings = [f"{odd} Werte sind keine Zahl (siehe value_raw)"] if odd else []
    fields = [pa.field(k, v.type, nullable=k not in {"table_code", "row_key"}) for k, v in columns.items()]
    return ParsedDataset(table_code, title, pa.table(list(columns.values()), schema=pa.schema(fields)), warnings)


SOURCES: dict[str, Callable[[], Any]] = {
    OilBulletinClient.DATABASE: OilBulletinClient.from_env,
    EiaClient.DATABASE: EiaClient.from_env,
}
FORMATS = {OilBulletinClient.FORMAT, EiaClient.FORMAT}
ATTRIBUTION = {
    OilBulletinClient.DATABASE: "Quelle: Europäische Kommission, Weekly Oil Bulletin",
    EiaClient.DATABASE: "Quelle: U.S. Energy Information Administration (EIA)",
}

__all__ = ["ATTRIBUTION", "EiaClient", "EnergieError", "FORMATS", "OilBulletinClient", "SOURCES",
           "build_dataset", "parse", "parse_eia", "parse_oil_bulletin"]
