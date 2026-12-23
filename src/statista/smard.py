"""Strommarktdaten der Bundesnetzagentur (SMARD.de): Großhandelspreise, Erzeugung, Verbrauch.

SMARD veröffentlicht die Marktdaten unter CC BY 4.0, Quellenangabe „Bundesnetzagentur |
SMARD.de“ (https://www.smard.de/home/datennutzung). **Ausnahme in Prüfung:** Für die
Großhandelspreise prüft die Bundesnetzagentur die Lizenzierung im Festlegungsverfahren HEDWIG
und will ein neues Konzept aufstellen (Stand 22.12.2026). Vor kommerzieller Weitergabe der
Preise also die Seite erneut prüfen; Erzeugung und Verbrauch betrifft das nicht.

Abruf ohne Anmeldung über die Diagramm-Schnittstelle der Seite: je Reihe (Filter-Nummer und
Region) ein Index mit den Startzeiten der Abschnitte, dann je Abschnitt eine JSON-Datei mit
``[Zeitstempel in ms, Wert]``. Abschnitte sind bei Stunden- und Viertelstundenwerten eine
Woche lang, bei Tageswerten ein Jahr. Zeitstempel sind Zeitpunkte (UTC), Tage beginnen um
Mitternacht deutscher Zeit.

Preise in EUR je MWh (Day-Ahead), Erzeugung und Verbrauch in MWh je Zeitabschnitt.
"""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .basis import DatasetClient, QuelleError, build_dataset, check_filters, year
from .client import FileResult

DATABASE = "smard"
FORMAT = "smardjson"
BASE_URL = "https://www.smard.de/app/chart_data/"
ATTRIBUTION = "Quelle: Bundesnetzagentur | SMARD.de (CC BY 4.0)"
LICENSE_NOTE = ("Die Lizenzierung der Großhandelspreise prüft die Bundesnetzagentur derzeit "
                "(Festlegungsverfahren HEDWIG); Erzeugung und Verbrauch stehen unter CC BY 4.0.")
TZ = ZoneInfo("Europe/Berlin")

#: Day-Ahead-Preise: Filter → (Code, Gebotszone). Alle Reihen liegen unter der Region DE-LU.
#: 258 ist in Beschreibungen der Schnittstelle doppelt als „Polen“ geführt; die Werte sind
#: die von Schweden 4 (verglichen mit Energy-Charts am 22.12.2026).
PRICE_ZONES: dict[int, tuple[str, str]] = {
    4169: ("DE-LU", "Deutschland/Luxemburg"), 5078: ("DE-LU-NB", "Nachbarländer von DE/LU (Durchschnitt)"),
    4170: ("AT", "Österreich"), 4996: ("BE", "Belgien"), 252: ("DK1", "Dänemark 1 (West)"),
    253: ("DK2", "Dänemark 2 (Ost)"), 254: ("FR", "Frankreich"), 255: ("IT-NORD", "Italien (Nord)"),
    256: ("NL", "Niederlande"), 4997: ("NO2", "Norwegen 2 (Süd)"), 257: ("PL", "Polen"),
    258: ("SE4", "Schweden 4 (Süd)"), 259: ("CH", "Schweiz"), 260: ("SI", "Slowenien"),
    261: ("CZ", "Tschechien"), 262: ("HU", "Ungarn"),
}
PRICE_REGION = "DE-LU"

#: Erzeugung (Region DE): Filter → (Code, Energieträger, erneuerbar?)
GENERATION: dict[int, tuple[str, str, bool]] = {
    4068: ("photovoltaik", "Photovoltaik", True), 4067: ("wind_onshore", "Wind an Land", True),
    1225: ("wind_offshore", "Wind auf See", True), 4066: ("biomasse", "Biomasse", True),
    1226: ("wasserkraft", "Wasserkraft", True), 1228: ("sonstige_erneuerbare", "Sonstige Erneuerbare", True),
    1223: ("braunkohle", "Braunkohle", False), 4069: ("steinkohle", "Steinkohle", False),
    4071: ("erdgas", "Erdgas", False), 4070: ("pumpspeicher", "Pumpspeicher", False),
    1227: ("sonstige_konventionelle", "Sonstige Konventionelle", False),
    1224: ("kernenergie", "Kernenergie", False),
}
#: Verbrauch (Region DE): Filter → (Code, Bezeichnung)
CONSUMPTION: dict[int, tuple[str, str]] = {
    410: ("netzlast", "Netzlast (Stromverbrauch gesamt)"), 4359: ("residuallast", "Residuallast"),
    4387: ("pumpspeicher_verbrauch", "Pumpspeicher (Verbrauch)"),
}
MIX_REGION = "DE"

#: Datensatz → (Bezeichnung, Auflösung, Art, Startjahr ohne Filter; None = ganze Reihe)
DATASETS: dict[str, tuple[str, str, str, int | None]] = {
    "strompreise_taeglich": ("Day-Ahead-Großhandelspreise je Gebotszone, Tagesmittel (EUR je MWh)",
                             "day", "preise", None),
    "strompreise_stuendlich": ("Day-Ahead-Großhandelspreise je Gebotszone, Stundenwerte (EUR je MWh)",
                               "hour", "preise", -1),
    "strommix_taeglich": ("Stromerzeugung je Energieträger und Stromverbrauch in Deutschland, je Tag (MWh)",
                          "day", "mix", None),
}
GROUPS = {"preis": "Day-Ahead-Preis", "erzeugung_erneuerbar": "Erzeugung erneuerbar",
          "erzeugung_konventionell": "Erzeugung konventionell", "verbrauch": "Verbrauch"}
RESOLUTION = {"day": ("D", "täglich"), "hour": ("H", "stündlich"), "quarterhour": ("Q", "viertelstündlich")}


def series_list(kind: str) -> list[dict[str, Any]]:
    """Alle Reihen einer Art mit Filter, Region, Code, Bezeichnung und Einheit."""
    if kind == "preise":
        return [{"filter": f, "region": PRICE_REGION, "code": c, "label": label, "group": "preis",
                 "unit": "EUR je MWh"} for f, (c, label) in PRICE_ZONES.items()]
    return ([{"filter": f, "region": MIX_REGION, "code": c, "label": label,
              "group": "erzeugung_erneuerbar" if renewable else "erzeugung_konventionell", "unit": "MWh"}
             for f, (c, label, renewable) in GENERATION.items()]
            + [{"filter": f, "region": MIX_REGION, "code": c, "label": label, "group": "verbrauch", "unit": "MWh"}
               for f, (c, label) in CONSUMPTION.items()])


class SmardClient(DatasetClient):
    DATABASE = DATABASE
    FORMAT = FORMAT
    label = "SMARD"

    def __init__(self, base_url: str = BASE_URL, *, timeout: float = 60.0,
                 transport: httpx.BaseTransport | None = None, pause: float = 0.05) -> None:
        super().__init__(timeout=timeout, transport=transport)
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self.pause = pause  # zwischen den vielen kleinen Abrufen eines Datensatzes

    @classmethod
    def from_env(cls, **kwargs: Any) -> "SmardClient":
        return cls(os.environ.get("SMARD_BASE_URL") or BASE_URL, **kwargs)

    def source_url(self, table: str) -> str:
        return "https://www.smard.de/home/downloadcenter/download-marktdaten/"

    # ----------------------------------------------------------- schnittstelle
    def _json(self, path: str) -> Any:
        """GET mit drei Versuchen bei 5xx und Verbindungsfehlern (es sind viele kleine Abrufe)."""
        for attempt in range(3):
            try:
                return self._get(f"{self.base_url}{path}").json()
            except (httpx.HTTPStatusError, httpx.TransportError):
                if attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))
        raise AssertionError("unreachable")

    def index(self, filter_id: int, region: str, resolution: str) -> list[int]:
        try:
            return [int(t) for t in self._json(f"{filter_id}/{region}/index_{resolution}.json")["timestamps"]]
        except (KeyError, TypeError) as exc:
            raise QuelleError(-1, f"SMARD: Index von Reihe {filter_id}/{region} unlesbar") from exc

    def chunk(self, filter_id: int, region: str, resolution: str, start: int) -> list[list[Any]]:
        body = self._json(f"{filter_id}/{region}/{filter_id}_{region}_{resolution}_{start}.json")
        try:
            return [[int(t), v] for t, v in body["series"]]
        except (KeyError, TypeError, ValueError) as exc:
            raise QuelleError(-1, f"SMARD: Abschnitt {start} von Reihe {filter_id}/{region} unlesbar") from exc

    def series(self, filter_id: int, region: str, resolution: str, start_ms: int | None = None,
               end_ms: int | None = None) -> list[list[Any]]:
        """Werte ``[ms, Wert|None]`` einer Reihe zwischen ``start_ms`` (inkl.) und ``end_ms`` (exkl.)."""
        starts = self.index(filter_id, region, resolution)
        points: list[list[Any]] = []
        for i, chunk_start in enumerate(starts):
            chunk_end = starts[i + 1] if i + 1 < len(starts) else None
            if end_ms is not None and chunk_start >= end_ms:
                break
            if start_ms is not None and chunk_end is not None and chunk_end <= start_ms:
                continue
            points += [p for p in self.chunk(filter_id, region, resolution, chunk_start)
                       if (start_ms is None or p[0] >= start_ms) and (end_ms is None or p[0] < end_ms)]
            if self.pause:
                time.sleep(self.pause)
        return points

    # ------------------------------------------------------------------ import
    def _load_catalog(self) -> list[dict[str, Any]]:
        """Stand = Erstellzeit des jüngsten Tagesabschnitts (Preise DE/LU bzw. Netzlast)."""
        updated: dict[str, date | None] = {}
        for kind, (f, region) in {"preise": (4169, PRICE_REGION), "mix": (410, MIX_REGION)}.items():
            starts = self.index(f, region, "day")
            body = self._json(f"{f}/{region}/{f}_{region}_day_{starts[-1]}.json")
            created = (body.get("meta_data") or {}).get("created")
            updated[kind] = datetime.fromtimestamp(created / 1000, TZ).date() if created else date.today()
        first = {"preise": 2015, "mix": 2015}
        return [{"Code": code, "Content": title,
                 "Time": f"{date.today().year + start if start else first[kind]}–",
                 "Updated": updated[kind], "ValueCount": None}
                for code, (title, _, kind, start) in DATASETS.items()]

    def tablefile(self, name: str, format: str = FORMAT, *, wait_for_job: bool = True,
                  **params: Any) -> FileResult:
        """Alle Reihen eines Datensatzes als eine JSON-Datei. Filter: ``startyear``, ``endyear``.

        Stundenwerte sind je Reihe ein Abruf pro Woche; ohne ``startyear`` werden deshalb nur
        das Vorjahr und das laufende Jahr geholt.
        """
        name = name.lower()
        if name not in DATASETS:
            raise QuelleError(404, f"SMARD: unbekannter Datensatz {name!r}, möglich: {', '.join(DATASETS)}")
        params = check_filters(self.label, params, {"startyear", "endyear"})
        title, resolution, kind, default_start = DATASETS[name]
        first = year(params["startyear"], "startyear") if "startyear" in params else (
            date.today().year + default_start if default_start is not None else None)
        last = year(params["endyear"], "endyear") if "endyear" in params else None
        start_ms = _year_start_ms(first) if first else None
        end_ms = _year_start_ms(last + 1) if last else None
        out_series = []
        for s in series_list(kind):
            points = [p for p in self.series(s["filter"], s["region"], resolution, start_ms, end_ms) if p[1] is not None]
            out_series.append({**s, "points": points})
        if not any(s["points"] for s in out_series):
            raise QuelleError(-1, f"SMARD: keine Werte für {name} im gewählten Zeitraum")
        out = {"source": self.source_url(name), "dataset": name, "title": title, "resolution": resolution,
               "kind": kind, "series": out_series}
        return FileResult(json.dumps(out, ensure_ascii=False).encode(), "application/json", f"{name}.json")


def _year_start_ms(y: int) -> int:
    return int(datetime(y, 1, 1, tzinfo=TZ).timestamp() * 1000)


def local_time(ms: int, resolution: str) -> str:
    """Zeitstempel → Text: Tage als Datum, sonst Ortszeit mit Abstand zu UTC (eindeutig bei Zeitumstellung)."""
    moment = datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(TZ)
    if resolution in {"day", "week", "month", "year"}:
        return moment.date().isoformat()
    return moment.isoformat(timespec="minutes")


def parse(content: bytes, table_code: str, *, title: str = "") -> Any:
    """JSON aus :meth:`SmardClient.tablefile` → Silver-Spalten wie bei Eurostat."""
    try:
        body = json.loads(content)
        resolution, kind, series = body["resolution"], body["kind"], body["series"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"keine SMARD-Datei aus dem Import ({exc})") from exc
    rows = []
    for s in series:
        if kind == "preise":
            dims = {"gebotszone": (s["code"], s["label"])}
            region = None
        else:
            dims = {"kennzahl": (s["code"], s["label"]), "bereich": (s["group"], GROUPS.get(s["group"]))}
            region = s["region"]
        rows += [{"time": local_time(t, resolution), "region": region, "value_raw": v, "unit": s["unit"],
                  "dims": dims} for t, v in s["points"]]
    return build_dataset(rows, table_code, title or body.get("title") or "SMARD",
                         RESOLUTION.get(resolution, (resolution, None)), {"DE": "Deutschland"})


__all__ = ["ATTRIBUTION", "CONSUMPTION", "DATABASE", "DATASETS", "FORMAT", "GENERATION", "LICENSE_NOTE",
           "PRICE_ZONES", "SmardClient", "local_time", "parse", "series_list"]
