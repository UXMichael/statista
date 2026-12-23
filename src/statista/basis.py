"""Gemeinsames Gerüst für kleine Quellen mit wenigen, fest bekannten Datensätzen.

Genutzt von :mod:`statista.energie` (Weekly Oil Bulletin, EIA), :mod:`statista.ezb`
und :mod:`statista.bundesbank`.
Ein Client hat dieselben Aufrufe wie :class:`~statista.eurostat.EurostatClient`, soweit der
Import sie braucht; :func:`build_dataset` erzeugt dieselben Silver-Spalten wie bei Eurostat.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx

from .errors import GenesisError

#: Die Firewall der EIA (Akamai) weist manche Kennungen mit 403 ab, darunter die des
#: GENESIS-Clients und „statista/0.1“; diese nahm sie im Test (22.12.2026) an.
USER_AGENT = f"statista-energie/0.1 python-httpx/{httpx.__version__}"


class QuelleError(GenesisError):
    """Quelle hat die Anfrage abgelehnt oder etwas Unerwartetes geliefert."""


def check_filters(source: str, params: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    params = {k: v for k, v in params.items() if v not in (None, "")}
    if str(params.get("startyear")) == "1900":  # ganze Zeitreihe
        del params["startyear"]
    unknown = sorted(params.keys() - allowed)
    if unknown:
        raise QuelleError(400, f"{source}: Filter {', '.join(unknown)} gibt es hier nicht")
    return params


def year(value: Any, name: str) -> int:
    try:
        return int(str(value))
    except ValueError:
        raise QuelleError(400, f"{name} muss eine Jahreszahl sein, nicht {value!r}") from None


class DatasetClient:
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
        return self._check(self._http.get(url, params=params or None))

    def _check(self, response: httpx.Response) -> httpx.Response:
        # 5xx und ggf. 429 wiederholt der Import selbst, alles andere ist endgültig
        retryable = response.status_code >= 500 or (response.status_code == 429 and self.retry_rate_limit)
        if response.is_error and not retryable:
            raise QuelleError(response.status_code, f"{self.label}: {self._reason(response)}")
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



def build_dataset(rows: list[dict[str, Any]], table_code: str, title: str, freq: tuple[str, str | None],
                  region_labels: dict[str, str] | None = None) -> Any:
    """Zeilen (``time``, ``region``, ``value_raw``, ``unit``, ``dims``) in Silver-Spalten umwandeln.

    Optional je Zeile: ``flag`` (Kennzeichen des Werts) und ``level`` (Regionalebene als Code und
    Bezeichnung; ohne sie wird die Ebene wie bei Eurostat aus dem Code abgeleitet).
    """
    import pyarrow as pa

    from .eurostat import ParsedDataset, region_level
    from .silver import SilverValidationError, column_name

    if not rows:
        raise SilverValidationError("Datei enthält keine Werte")
    dims = list(rows[0]["dims"])
    has_region = any(r["region"] for r in rows)
    cols: dict[str, list[Any]] = {k: [] for k in ("time", "year", "value", "value_raw", "value_unit", "value_flag",
                                                "row_key")}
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
        cols["value_flag"].append(r.get("flag"))
        if has_region:
            level, level_label = r.get("level") or region_level(r["region"])
            cols["region_level"].append(level)
            cols["region_level_label"].append(level_label)
            cols["region_code"].append(r["region"])
            cols["region_label"].append((region_labels or {}).get(r["region"]))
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
                "value_raw": pa.array(cols["value_raw"], text), "value_flag": pa.array(cols["value_flag"], text),
                "value_seq": pa.array([1] * n, int32), "row_key": pa.array(cols["row_key"], text)}
    for name in names.values():
        columns[name] = pa.array(cols[name], text)
        columns[f"{name}_label"] = pa.array(cols[f"{name}_label"], text)
    warnings = [f"{odd} Werte sind keine Zahl (siehe value_raw)"] if odd else []
    fields = [pa.field(k, v.type, nullable=k not in {"table_code", "row_key"}) for k, v in columns.items()]
    return ParsedDataset(table_code, title, pa.table(list(columns.values()), schema=pa.schema(fields)), warnings)
