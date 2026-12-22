"""Euro-Referenzkurse der Europäischen Zentralbank (ECB Data Portal, ohne Anmeldung).

Die EZB veröffentlicht an jedem Arbeitstag gegen 16 Uhr die Kurse von rund 30 Währungen
gegenüber dem Euro, seit 1999; abgelöste Währungen (z.B. CYP, EEK) bleiben bis zu ihrem
Ende enthalten. Ein Wert heißt: so viele Einheiten der Fremdwährung kostet 1 Euro.

Nutzung nach der Weiterverwendungsregel des ESZB auch kommerziell und kostenlos, wenn die
Quelle genannt wird („Quelle: EZB-Statistiken“) und die Werte nicht verändert werden:
https://www.ecb.europa.eu/stats/ecb_statistics/governance_and_quality_framework/html/usage_policy.en.html

Abruf über die SDMX-Schnittstelle als CSV, nur Schlüssel und Werte (``detail=dataonly``);
die Tagesreihe ist komprimiert etwa 1,5 MB groß.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import date
from typing import Any

import httpx

from .basis import DatasetClient, QuelleError, build_dataset, check_filters, year
from .client import FileResult

DATABASE = "ezb"
FORMAT = "ecbcsv"
BASE_URL = "https://data-api.ecb.europa.eu/service/"
ATTRIBUTION = "Quelle: EZB-Statistiken (ECB Data Portal)"

#: Datensatz → (Bezeichnung, SDMX-Schlüssel im Datenfluss EXR, Häufigkeit)
DATASETS: dict[str, tuple[str, str, tuple[str, str]]] = {
    "eurokurse_taeglich": ("Euro-Referenzkurse der EZB, täglich (Fremdwährung je 1 Euro)",
                           "D..EUR.SP00.A", ("D", "täglich")),
    "eurokurse_monatlich": ("Euro-Referenzkurse der EZB, Monatsdurchschnitt (Fremdwährung je 1 Euro)",
                            "M..EUR.SP00.A", ("M", "monatlich")),
}

CURRENCIES = {
    "ARS": "Argentinischer Peso", "AUD": "Australischer Dollar", "BGN": "Bulgarischer Lew",
    "BRL": "Brasilianischer Real", "CAD": "Kanadischer Dollar", "CHF": "Schweizer Franken",
    "CNY": "Chinesischer Renminbi Yuan", "CYP": "Zypern-Pfund", "CZK": "Tschechische Krone",
    "DKK": "Dänische Krone", "DZD": "Algerischer Dinar", "EEK": "Estnische Krone", "GBP": "Pfund Sterling",
    "GRD": "Griechische Drachme", "HKD": "Hongkong-Dollar", "HRK": "Kroatische Kuna", "HUF": "Ungarischer Forint",
    "IDR": "Indonesische Rupiah", "ILS": "Israelischer Schekel", "INR": "Indische Rupie",
    "ISK": "Isländische Krone", "JPY": "Japanischer Yen", "KRW": "Südkoreanischer Won",
    "LTL": "Litauischer Litas", "LVL": "Lettischer Lats", "MAD": "Marokkanischer Dirham",
    "MTL": "Maltesische Lira", "MXN": "Mexikanischer Peso", "MYR": "Malaysischer Ringgit",
    "NOK": "Norwegische Krone", "NZD": "Neuseeland-Dollar", "PHP": "Philippinischer Peso",
    "PLN": "Polnischer Zloty", "RON": "Rumänischer Leu", "RUB": "Russischer Rubel",
    "SEK": "Schwedische Krone", "SGD": "Singapur-Dollar", "SIT": "Slowenischer Tolar",
    "SKK": "Slowakische Krone", "THB": "Thailändischer Baht", "TRY": "Türkische Lira",
    "TWD": "Taiwan-Dollar", "USD": "US-Dollar", "ZAR": "Südafrikanischer Rand",
}
_HEADER = ["KEY", "FREQ", "CURRENCY", "CURRENCY_DENOM", "EXR_TYPE", "EXR_SUFFIX", "TIME_PERIOD", "OBS_VALUE"]


class EzbClient(DatasetClient):
    DATABASE = DATABASE
    FORMAT = FORMAT
    label = "EZB"

    def __init__(self, base_url: str = BASE_URL, *, timeout: float = 300.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        super().__init__(timeout=timeout, transport=transport)
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"

    @classmethod
    def from_env(cls, **kwargs: Any) -> "EzbClient":
        return cls(os.environ.get("EZB_BASE_URL") or BASE_URL, **kwargs)

    def source_url(self, table: str) -> str:
        return f"{self.base_url}data/EXR/{DATASETS[table][1]}"

    def _load_catalog(self) -> list[dict[str, Any]]:
        """Stand je Datensatz = jüngster Wert des US-Dollars (eine kleine Anfrage je Datensatz)."""
        items = []
        for code, (title, key, _) in DATASETS.items():
            latest = self._get(f"{self.base_url}data/EXR/{key.replace('..', '.USD.')}", format="csvdata",
                               detail="dataonly", lastNObservations=1).text
            periods = [r.get("TIME_PERIOD", "") for r in csv.DictReader(io.StringIO(latest))]
            items.append({"Code": code, "Content": title, "Time": f"1999–{(periods[-1] if periods else '')[:4]}",
                          "Updated": _period_date(periods[-1]) if periods else None, "ValueCount": None})
        return items

    def tablefile(self, name: str, format: str = FORMAT, *, wait_for_job: bool = True,
                  **params: Any) -> FileResult:
        """Datensatz als CSV. Filter: ``startyear``, ``endyear``."""
        name = name.lower()
        if name not in DATASETS:
            raise QuelleError(404, f"EZB: unbekannter Datensatz {name!r}, möglich: {', '.join(DATASETS)}")
        params = check_filters(self.label, params, {"startyear", "endyear"})
        query: dict[str, Any] = {"format": "csvdata", "detail": "dataonly"}
        if "startyear" in params:
            query["startPeriod"] = str(year(params["startyear"], "startyear"))
        if "endyear" in params:
            query["endPeriod"] = str(year(params["endyear"], "endyear"))
        content = self._get(self.source_url(name), **query).content
        if content.split(b"\n", 1)[0].strip().decode("utf-8-sig", "replace").split(",") != _HEADER:
            raise QuelleError(-1, "EZB: Antwort ist keine CSV mit den erwarteten Spalten")
        return FileResult(content, "text/csv", f"{name}.csv")


def _period_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value if len(value) == 10 else f"{value[:7]}-01")
    except ValueError:
        return None


def parse(content: bytes, table_code: str, *, title: str = "") -> Any:
    """CSV aus :meth:`EzbClient.tablefile` → Silver-Spalten wie bei Eurostat.

    Tage ohne Kurs (Feiertage) haben in der Datei einen leeren Wert und werden ausgelassen.
    """
    from .silver import SilverValidationError

    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    if reader.fieldnames != _HEADER:
        raise SilverValidationError(f"Spalten {reader.fieldnames} statt {_HEADER} – keine EZB-Datei?")
    rows, freq = [], None
    for r in reader:
        if not r["OBS_VALUE"].strip():
            continue
        freq = freq or r["FREQ"]
        currency = r["CURRENCY"]
        rows.append({"time": r["TIME_PERIOD"], "region": None, "value_raw": r["OBS_VALUE"],
                     "unit": f"{currency} je 1 {r['CURRENCY_DENOM']}",
                     "dims": {"waehrung": (currency, CURRENCIES.get(currency))}})
    info = DATASETS.get(table_code)
    frequency = info[2] if info else ({"D": ("D", "täglich"), "M": ("M", "monatlich")}.get(freq or "", (freq, None)))
    return build_dataset(rows, table_code, title or (info[0] if info else "EZB-Wechselkurse"), frequency)
