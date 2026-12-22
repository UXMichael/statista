"""Gebietsgrenzen für Karten: BKG-Verwaltungsgebiete (VG250) → Iceberg-Namespace ``geo``.

Quelle ist der WFS des Bundesamts für Kartographie und Geodäsie
(https://sgx.geodatenzentrum.de/wfs_vg250, Lizenz dl-de/by-2.0,
„© GeoBasis-DE / BKG“, Stand jeweils 01.01.). Die Flächen werden in WGS84
(EPSG:4326) geholt, je Gebiet zusammengeführt und für Karten vereinfacht.

Es entstehen zwei Tabellen, beide mit dem amtlichen Schlüssel in ``region_code``,
der zu ``region_code`` der Silver-Tabellen passt (Land ``09``, Regierungsbezirk
``091``, Kreis ``09564``, Gemeinde ``09564000``, Deutschland ``DG``):

``geo.regionen``          eine Zeile je Gebiet: Name, Ebene, ISO-Code (Länder),
                          Mittelpunkt (``lon``/``lat``), Fläche, Umriss als GeoJSON
``geo.regionen_flaechen`` eine Zeile je Teilfläche (Inseln, Exklaven einzeln), Spalte
                          ``umriss`` als JSON-Ringliste für die deck.gl-Polygonkarte
                          in Superset (Kodierung „JSON“). Die Spalte heißt bewusst nicht
                          ``polygon``: dieser Name kollidiert in Superset mit dem Feld,
                          in das die Karte die Fläche schreibt, und die Karte bleibt leer.
"""

from __future__ import annotations

import json
import logging
import os
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

log = logging.getLogger("statista.geo")

WFS_URL = "https://sgx.geodatenzentrum.de/wfs_vg250"
NAMESPACE = "geo"
ATTRIBUTION = "© GeoBasis-DE / BKG (dl-de/by-2.0)"


@dataclass(frozen=True)
class Level:
    code: str          # Regionalmerkmal in GENESIS
    layer: str         # WFS-Feature-Typ
    label: str
    tolerance: float   # Vereinfachung in Grad (≈ 1° Breite = 111 km)
    per_land: bool = False  # in 16 Teilen holen (große Ebenen)


LEVELS = {
    "DINSG": Level("DINSG", "vg250:vg250_sta", "Deutschland", 0.01),
    "DLAND": Level("DLAND", "vg250:vg250_lan", "Bundesländer", 0.004),
    "REGBEZ": Level("REGBEZ", "vg250:vg250_rbz", "Regierungsbezirke", 0.003),
    "KREISE": Level("KREISE", "vg250:vg250_krs", "Kreise und kreisfreie Städte", 0.0015),
    "GEMEINDE": Level("GEMEINDE", "vg250:vg250_gem", "Gemeinden", 0.0005, per_land=True),
}

#: ISO 3166-2 der Länder; die Länderkarte („Country Map“) in Superset nutzt diese Codes.
ISO_3166_2 = {
    "01": "DE-SH", "02": "DE-HH", "03": "DE-NI", "04": "DE-HB", "05": "DE-NW", "06": "DE-HE",
    "07": "DE-RP", "08": "DE-BW", "09": "DE-BY", "10": "DE-SL", "11": "DE-BE", "12": "DE-BB",
    "13": "DE-MV", "14": "DE-SN", "15": "DE-ST", "16": "DE-TH",
}


# ------------------------------------------------------------------ download
def _filter_xml(prop: str, value: str) -> str:
    return (f'<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0"><fes:PropertyIsEqualTo>'
            f"<fes:ValueReference>{prop}</fes:ValueReference><fes:Literal>{value}</fes:Literal>"
            f"</fes:PropertyIsEqualTo></fes:Filter>")


def fetch_layer(level: Level, http: Any = None, url: str | None = None) -> list[dict[str, Any]]:
    """Alle Features einer Ebene als GeoJSON-Features (WGS84)."""
    import httpx

    url = url or os.environ.get("STATISTA_GEO_WFS_URL") or WFS_URL
    own = http is None
    http = http or httpx.Client(timeout=httpx.Timeout(300.0, connect=30.0), follow_redirects=True)
    params = {"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature", "TYPENAMES": level.layer,
              "OUTPUTFORMAT": "application/json", "SRSNAME": "EPSG:4326"}
    parts: list[str | None] = [_filter_xml("sn_l", land) for land in ISO_3166_2] if level.per_land else [None]
    features: list[dict[str, Any]] = []
    def get(extra: dict[str, str]) -> list[dict[str, Any]]:
        r = http.get(url, params={**params, **extra})
        r.raise_for_status()
        return r.json().get("features") or []

    try:
        for flt in parts:
            try:
                got = get({"FILTER": flt} if flt else {})
            except (httpx.HTTPStatusError, ValueError):
                if not flt:
                    raise
                # Filter nicht unterstützt: ganze Ebene in einem Abruf holen
                log.warning("%s: Abruf je Land fehlgeschlagen, hole alles auf einmal", level.label)
                return get({})
            log.info("%s: %d Features", level.label, len(got))
            features.extend(got)
    finally:
        if own:
            http.close()
    return features


# ------------------------------------------------------------------ geometry
def _swap_if_latlon(geom: Any) -> Any:
    """Manche WFS liefern EPSG:4326 als Breite/Länge. Deutschland: Länge 5–16°, Breite 47–56°."""
    import shapely

    c = geom.representative_point()
    if c.x > 40 and c.y < 20:
        return shapely.transform(geom, lambda xy: xy[:, ::-1])
    return geom


def _round(geom: Any, digits: int = 5) -> Any:
    from shapely import set_precision

    return set_precision(geom, 10 ** -digits)


def _polygons(geom: Any) -> list[Any]:
    if geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    if geom.geom_type == "MultiPolygon":
        return list(geom.geoms)
    if hasattr(geom, "geoms"):
        return [p for g in geom.geoms for p in _polygons(g)]
    return []


def _rings(poly: Any) -> list[list[list[float]]]:
    return [[[round(x, 5), round(y, 5)] for x, y, *_ in ring.coords]
            for ring in [poly.exterior, *poly.interiors]]


def _area_km2(geom: Any) -> float:
    """Fläche aus Grad in km² (flächentreu genähert über die Breite des Mittelpunkts)."""
    import math

    lat = geom.representative_point().y
    return geom.area * 111.32 ** 2 * math.cos(math.radians(lat))


def build_rows(level: Level, features: Iterable[dict[str, Any]], stand: str) -> tuple[list[dict], list[dict]]:
    """Features je amtlichem Schlüssel zusammenführen, vereinfachen, in Tabellenzeilen umwandeln.

    Aus VG250 werden nur Landflächen genommen (``gf`` = 4); Gewässer wie Bodensee
    oder Küstenmeer bleiben weg. Liefert eine Ebene keine solchen Flächen, gilt alles.
    """
    from shapely.geometry import mapping, shape
    from shapely.ops import unary_union

    feats = [({k.lower(): v for k, v in (f.get("properties") or {}).items()}, f.get("geometry"))
             for f in features if f.get("geometry")]
    land = [(p, g) for p, g in feats if str(p.get("gf", "")).strip() == "4"]
    groups: dict[str, dict[str, Any]] = {}
    for props, geometry in land or feats:
        code = "DG" if level.code == "DINSG" else str(props.get("ags") or "").strip()
        if not code:
            continue
        g = groups.setdefault(code, {"props": props, "geoms": []})
        g["geoms"].append(_swap_if_latlon(shape(geometry)))

    regions, parts = [], []
    loaded = datetime.now(timezone.utc)
    for code, g in sorted(groups.items()):
        props = g["props"]
        merged = unary_union(g["geoms"]) if len(g["geoms"]) > 1 else g["geoms"][0]
        area = _area_km2(merged)
        simple = merged.simplify(level.tolerance, preserve_topology=True)
        if simple.is_empty:
            simple = merged
        simple = _round(simple)
        polys = _polygons(simple)
        point = merged.representative_point()
        name = "Deutschland" if level.code == "DINSG" else str(props.get("gen") or "")
        regions.append({
            "region_level": level.code, "region_level_label": level.label, "region_code": code,
            "region_name": name, "region_type": props.get("bez") or None,
            "land_code": code[:2] if code != "DG" else None,
            "iso_3166_2": ISO_3166_2.get(code) if level.code == "DLAND" else None,
            "lon": round(point.x, 5), "lat": round(point.y, 5), "area_km2": round(area, 2),
            "geometry": json.dumps(mapping(simple), separators=(",", ":")),
            "source": ATTRIBUTION, "stand": stand, "loaded_at": loaded,
        })
        for i, poly in enumerate(polys, start=1):
            parts.append({
                "region_level": level.code, "region_code": code, "region_name": name, "part": i,
                "umriss": json.dumps(_rings(poly), separators=(",", ":")),
                "lon": round(point.x, 5), "lat": round(point.y, 5),
            })
    return regions, parts


# ------------------------------------------------------------------ iceberg
def _schemas() -> tuple[Any, Any]:
    import pyarrow as pa

    regionen = pa.schema([
        ("region_level", pa.string()), ("region_level_label", pa.string()), ("region_code", pa.string()),
        ("region_name", pa.string()), ("region_type", pa.string()), ("land_code", pa.string()),
        ("iso_3166_2", pa.string()), ("lon", pa.float64()), ("lat", pa.float64()),
        ("area_km2", pa.float64()), ("geometry", pa.large_string()), ("source", pa.string()),
        ("stand", pa.string()), ("loaded_at", pa.timestamp("us", tz="UTC")),
    ])
    flaechen = pa.schema([
        ("region_level", pa.string()), ("region_code", pa.string()), ("region_name", pa.string()),
        ("part", pa.int32()), ("umriss", pa.large_string()), ("lon", pa.float64()), ("lat", pa.float64()),
    ])
    return regionen, flaechen


def write_tables(catalog: Any, regions: list[dict], parts: list[dict], levels: list[str],
                 names: tuple[str, str] = ("regionen", "regionen_flaechen")) -> None:
    """``geo.regionen`` und ``geo.regionen_flaechen`` schreiben; ersetzt die geladenen Ebenen."""
    import pyarrow as pa
    from pyiceberg.expressions import In

    s_reg, s_parts = _schemas()
    try:
        catalog.create_namespace(NAMESPACE)
    except Exception:  # noqa: BLE001 - existiert schon
        pass
    for name, schema, rows in ((names[0], s_reg, regions), (names[1], s_parts, parts)):
        data = pa.Table.from_pylist(rows, schema=schema)
        ident = f"{NAMESPACE}.{name}"
        try:
            tbl = catalog.load_table(ident)
        except Exception:  # noqa: BLE001 - noch nicht da
            tbl = catalog.create_table(ident, schema=schema)
        with warnings.catch_warnings():  # "Delete operation did not match any records" beim Erstladen
            warnings.filterwarnings("ignore", message="Delete operation did not match")
            tbl.overwrite(data, overwrite_filter=In("region_level", levels))
        log.info("%s: %d Zeilen", ident, data.num_rows)


@dataclass
class GeoResult:
    regions: dict[str, int]
    parts: int


def load(levels: Iterable[str] | None = None, *, catalog: Any = None,
         fetch: Callable[[Level], list[dict[str, Any]]] | None = None) -> GeoResult:
    """Ebenen holen und in Iceberg schreiben. ``levels`` Standard: alle."""
    wanted = [lv.upper() for lv in (levels or LEVELS)]
    unknown = [lv for lv in wanted if lv not in LEVELS]
    if unknown:
        raise ValueError(f"Unbekannte Ebene(n): {', '.join(unknown)} – erlaubt: {', '.join(LEVELS)}")
    if catalog is None:
        from .silver import ensure_warehouse, load_catalog

        ensure_warehouse()
        catalog = load_catalog()
    fetch = fetch or fetch_layer
    stand = f"01.01.{datetime.now().year}"
    regions, parts, counts = [], [], {}
    for code in wanted:
        level = LEVELS[code]
        r, p = build_rows(level, fetch(level), stand)
        if not r:
            raise RuntimeError(f"{level.label}: keine Flächen geliefert")
        counts[code] = len(r)
        regions += r
        parts += p
    write_tables(catalog, regions, parts, wanted)
    return GeoResult(counts, len(parts))
