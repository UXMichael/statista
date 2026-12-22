"""Europakarten: NUTS-Regionen aus EuroGlobalMap → ``geo.europa`` und ``geo.europa_flaechen``.

EuroGlobalMap (1:1 Mio.) von EuroGeographics ist offen und auch kommerziell nutzbar, wenn die
Quelle genannt wird: „© EuroGeographics 2026“ (https://www.mapsforeurope.org/licence). Die
NUTS-Grenzen von Eurostat/GISCO sind dagegen nur für nicht kommerzielle Zwecke frei.

Gelesen wird die Ebene ``NUTS_3``, entweder über den Webdienst (WFS, Schlüssel in
``EUROGEOGRAPHICS_TOKEN``) oder aus dem heruntergeladenen GeoPackage. NUTS 2, NUTS 1 und die
Staaten entstehen durch Zusammenfassen, weil jeder Code mit dem der höheren Ebene beginnt.
``region_code`` und ``region_level`` passen direkt zu den Tabellen in ``eurostat.*``.

Für Staaten ohne NUTS-Flächen (Türkei, Serbien, Ukraine …) kommt der Umriss des ganzen Landes aus
der Ebene ``PolbndA`` (Verwaltungsgebiete); sie gibt es nur auf der Ebene ``NUTS0``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import struct
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import eurostat, geo

log = logging.getLogger("statista.geo")

RELEASE = "2026"
ATTRIBUTION = f"© EuroGeographics {RELEASE}"
WFS_URL = "https://api.themapcloud.com/maps/wfs"
WFS_LAYER = "ome:egm_wfs_nuts_3"
WFS_STATES_LAYER = "ome:egm_wfs_polbnda"
#: Staaten, für die ein Umriss aus PolbndA genommen wird, wenn NUTS_3 keine Fläche enthält.
STATES = frozenset({"AD", "AM", "AZ", "BA", "BY", "GE", "MC", "MD", "ME", "MK", "RS", "RU", "SM", "TR", "UA", "VA",
                    "XK", "AL", "CH", "IS", "LI", "NO", "UK"})
#: Ländercodes in EuroGlobalMap, die bei Eurostat anders heißen.
_STATE_ALIASES = {"KS": "XK", "GB": "UK"}
TABLES = ("europa", "europa_flaechen")
_NUTS3 = re.compile(r"^[A-Z]{2}[0-9A-Z]{3}$")
_LAND_AREA = "2"  # TAA: 2 = Land, 7 = Binnengewässer
_STATE_LAND = {"2", "3", "4"}  # TAA in PolbndA: Haupt-, Neben- und Sondergebiete, ohne Gewässer
#: Codes in Eurostat-Tabellen, die keine Fläche haben können: „Extra-Regio“ (ATZZ) und Vergleichsländer
_NO_AREA = re.compile(r"^([A-Z]{2}Z{1,3}|US|JP|CA|CN|IN|KR|BR|MX|AU|NZ|ZA)$")


@dataclass(frozen=True)
class Level:
    code: str
    label: str
    length: int            # Zeichen des NUTS-Codes
    tolerance: float       # Vereinfachung in Grad
    min_part_km2: float    # kleinere Inseln entfallen (die größte Fläche bleibt immer)


LEVELS = [
    Level("NUTS0", "Staaten", 2, 0.02, 25),
    Level("NUTS1", "NUTS 1", 3, 0.015, 15),
    Level("NUTS2", "NUTS 2", 4, 0.01, 10),
    Level("NUTS3", "NUTS 3", 5, 0.005, 3),
]


@dataclass
class Area:
    """Eine Fläche mit NUTS-3-Code oder, aus PolbndA, mit zweistelligem Ländercode."""

    code: str
    name: str
    geometry: Any


class GeoSourceError(RuntimeError):
    """Grenzdaten nicht lesbar; die Meldung enthält nie den Schlüssel."""


# -------------------------------------------------------------------- quellen
def _area(props: dict[str, Any], geometry: Any) -> Area | None:
    props = {k.lower(): v for k, v in props.items()}
    code = str(props.get("nuts_code") or "").strip().upper()
    if geometry is None or geometry.is_empty or not _NUTS3.match(code):
        return None  # Staaten ohne NUTS-Einteilung tragen Platzhalter
    if props.get("taa") is not None and str(props["taa"]).strip() != _LAND_AREA:
        return None
    return Area(code, str(props.get("nuts_label") or "").strip(), geometry)


def _state(props: dict[str, Any], geometry: Any) -> Area | None:
    props = {k.lower(): v for k, v in props.items()}
    code = str(props.get("icc") or "").strip().upper()
    code = _STATE_ALIASES.get(code, code)
    if geometry is None or geometry.is_empty or code not in STATES:
        return None
    if props.get("taa") is not None and str(props["taa"]).strip() not in _STATE_LAND:
        return None
    return Area(code, "", geometry)


def _gpkg_geometry(blob: bytes | None) -> Any:
    """GeoPackage-Geometrie: Kopf mit variabel langer Umhüllenden, danach WKB."""
    import shapely

    if not blob or blob[:2] != b"GP":
        return None
    envelope = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}.get((blob[3] >> 1) & 7)
    return None if envelope is None else shapely.force_2d(shapely.from_wkb(blob[8 + envelope:]))


def read_file(path: str | os.PathLike[str]) -> list[Area]:
    """GeoPackage (auch im ZIP, so wie heruntergeladen)."""
    path = Path(path)
    if not path.is_file():
        raise GeoSourceError(f"Datei {path} nicht gefunden")
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf, tempfile.TemporaryDirectory() as tmp:
            names = [n for n in zf.namelist() if n.lower().endswith(".gpkg")]
            if len(names) != 1:
                raise GeoSourceError(f"{path.name} enthält {len(names)} GeoPackages (.gpkg), erwartet 1")
            log.info("Entpacke %s", names[0])
            return _read_gpkg(Path(zf.extract(names[0], tmp)))
    return _read_gpkg(path)


def _read_gpkg(path: Path) -> list[Area]:
    quote = lambda name: '"' + name.replace('"', '""') + '"'  # noqa: E731
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        layers = db.execute("SELECT table_name, column_name FROM gpkg_geometry_columns").fetchall()

        def rows(pattern: str, names: set[str], where: str = "", args: tuple[str, ...] = ()) -> Any:
            layer = next(((t, g) for t, g in layers if re.search(pattern, t, re.IGNORECASE)), None)
            if layer is None:
                return None
            table, geometry = layer
            columns = [r[1] for r in db.execute(f"PRAGMA table_info({quote(table)})")]
            wanted = [c for c in columns if c.lower() in names]
            sql = f"SELECT {', '.join(quote(c) for c in [geometry, *wanted])} FROM {quote(table)}{where}"
            return ((dict(zip(wanted, row[1:])), _gpkg_geometry(row[0])) for row in db.execute(sql, args))

        regions = rows(r"nuts_?3$", {"nuts_code", "nuts_label", "taa"})
        if regions is None:
            raise GeoSourceError(f"{path.name} enthält keine NUTS-Regionen (Ebene NUTS_3). "
                                 "Gebraucht wird EuroGlobalMap, nicht EuroRegionalMap.")
        areas = [a for props, geom in regions if (a := _area(props, geom))]
        codes = tuple(sorted(STATES | _STATE_ALIASES.keys()))
        states = rows(r"polbnda$", {"icc", "taa"}, f" WHERE ICC IN ({', '.join('?' * len(codes))})", codes)
        if states is None:
            log.warning("%s: Ebene PolbndA fehlt, Staaten ohne NUTS-Regionen bleiben leer", path.name)
            return areas
        return areas + [a for props, geom in states if (a := _state(props, geom))]
    except (sqlite3.DatabaseError, struct.error) as exc:
        raise GeoSourceError(f"{path.name} ist kein lesbares GeoPackage: {exc}") from exc
    finally:
        db.close()


def read_wfs(token: str, http: Any = None, url: str | None = None) -> list[Area]:
    """Ebene NUTS_3 über den Webdienst. ``token`` erscheint weder in Meldungen noch im Protokoll."""
    import httpx
    from shapely.geometry import shape

    url = url or os.environ.get("EUROGEOGRAPHICS_WFS_URL") or WFS_URL
    own = http is None
    http = http or httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0), follow_redirects=True)

    def get(**params: Any) -> Any:
        try:
            r = http.get(url, params={"SERVICE": "WFS", "VERSION": "2.0.0", **params, "token": token})
        except httpx.HTTPError as exc:
            # "from None": die Originalmeldung kann die Adresse samt Schlüssel enthalten
            raise GeoSourceError(f"Webdienst nicht erreichbar ({type(exc).__name__})") from None
        if r.status_code in (401, 403):
            raise GeoSourceError("Webdienst lehnt den Schlüssel ab. EUROGEOGRAPHICS_TOKEN prüfen.")
        if r.is_error:
            raise GeoSourceError(f"Webdienst antwortet mit HTTP {r.status_code}")
        return r

    def page(layer: str, **paging: Any) -> dict[str, Any]:
        r = get(REQUEST="GetFeature", TYPENAMES=layer, OUTPUTFORMAT="application/json", SRSNAME="EPSG:4326", **paging)
        try:
            data = r.json()
            data["features"]
        except (ValueError, KeyError, TypeError):
            reason = re.search(r"<(?:\w+:)?ExceptionText>\s*([^<]*)", r.text)
            text = (reason.group(1).strip() if reason else "Antwort ist kein GeoJSON").replace(token, "***")
            raise GeoSourceError(f"Webdienst: {text[:300]}. Alternative: Datei herunterladen, --datei") from None
        return data

    def features(layer: str, **query: Any) -> list[dict[str, Any]]:
        log.info("Hole %s vom Webdienst", layer)
        data = page(layer, **query)
        found = data["features"]
        total = data.get("numberMatched", data.get("totalFeatures"))
        while isinstance(total, int) and found and len(found) < total:  # Server begrenzt je Antwort
            more = page(layer, **query, COUNT=min(1000, total - len(found)), STARTINDEX=len(found))["features"]
            if not more:
                raise GeoSourceError(f"Webdienst liefert nur {len(found)} von {total} Flächen")
            found = found + more
        return [f for f in found if f.get("geometry")]

    try:
        names = re.findall(r"<(?:\w+:)?Name>\s*([^<\s]+)\s*<", get(REQUEST="GetCapabilities").text)
        pick = lambda pattern, default: next(  # noqa: E731
            (n for n in names if re.search(pattern, n, re.IGNORECASE)), default)
        areas = [a for f in features(pick(r"egm.*nuts_?3$", WFS_LAYER))
                 if (a := _area(f.get("properties") or {}, shape(f["geometry"])))]
        try:
            codes = ",".join(f"'{c}'" for c in sorted(STATES | _STATE_ALIASES.keys()))
            found = features(pick(r"egm.*polbnda$", WFS_STATES_LAYER), CQL_FILTER=f"icc IN ({codes})")
        except GeoSourceError as exc:  # die Regionen sind trotzdem brauchbar
            log.warning("Staaten ohne NUTS-Regionen bleiben leer: %s", exc)
            found = []
        return areas + [a for f in found if (a := _state(f.get("properties") or {}, shape(f["geometry"])))]
    finally:
        if own:
            http.close()


# ------------------------------------------------------------------ umwandeln
def _fix_axes(areas: list[Area]) -> None:
    """Breite/Länge vertauscht? In Deutschland ist die Länge (5–16°) immer kleiner als die Breite (47–56°)."""
    import shapely

    probe = next((a for a in areas if a.code.startswith("DE")), None)
    if probe is None:
        return
    p = probe.geometry.representative_point()
    if p.x > p.y:
        for a in areas:
            a.geometry = shapely.transform(a.geometry, lambda xy: xy[:, ::-1])


def _drop_islets(geom: Any, min_km2: float) -> Any:
    from shapely.geometry import MultiPolygon

    polys = sorted(geo._polygons(geom), key=lambda p: p.area, reverse=True)
    kept = polys[:1] + [p for p in polys[1:] if geo._area_km2(p) >= min_km2]
    return kept[0] if len(kept) == 1 else MultiPolygon(kept)


def build_rows(areas: list[Area], labels: dict[str, str] | None = None) -> tuple[list[dict], list[dict]]:
    """Zeilen für alle vier Ebenen. Gemeinsame Grenzen werden gemeinsam vereinfacht, ohne Lücken."""
    import shapely
    from shapely.geometry import mapping

    labels = labels or {}
    _fix_axes(areas)
    loaded = datetime.now(timezone.utc)
    regions, parts = [], []
    names = {a.code: a.name for a in areas}
    groups: dict[str, list[Any]] = {}
    for a in areas:
        groups.setdefault(a.code, []).append(a.geometry if a.geometry.is_valid else shapely.make_valid(a.geometry))
    nuts_countries = {code[:2] for code in groups if len(code) == 5}
    # Umrisse ganzer Staaten nur dort, wo es keine NUTS-Regionen gibt
    states = {code: shapely.union_all(geoms) for code, geoms in groups.items()
              if len(code) == 2 and code not in nuts_countries}
    merged = {code: shapely.union_all(geoms) for code, geoms in groups.items() if len(code) == 5}
    for level in reversed(LEVELS):  # von fein nach grob, jede Ebene aus der vorigen
        grouped: dict[str, list[Any]] = {}
        for code, geom in merged.items():
            grouped.setdefault(code[:level.length], []).append(geom)
        merged = {code: shapely.union_all(geoms) if len(geoms) > 1 else geoms[0] for code, geoms in grouped.items()}
        if level.code == "NUTS0":
            merged |= states
        codes = sorted(merged)
        shown = [shapely.MultiPolygon(geo._polygons(merged[c])) for c in codes]
        simplified = shapely.coverage_simplify(shown, level.tolerance)
        for code, full, simple in zip(codes, shown, simplified):
            geom = geo._round(_drop_islets(full if simple.is_empty else simple, level.min_part_km2))
            polys = geo._polygons(geom)
            if not polys:
                continue
            point = max(geo._polygons(full), key=lambda p: p.area).representative_point()
            name = labels.get(code) or names.get(code) or code
            common = {"region_level": level.code, "region_code": code, "region_name": name,
                      "lon": round(point.x, 5), "lat": round(point.y, 5)}
            regions.append({**common, "region_level_label": level.label, "region_type": None,
                            "land_code": code[:2], "iso_3166_2": None,
                            "area_km2": round(sum(geo._area_km2(p) for p in geo._polygons(full)), 2),
                            "geometry": json.dumps(mapping(geom), separators=(",", ":")),
                            "source": ATTRIBUTION, "stand": f"EuroGlobalMap {RELEASE}", "loaded_at": loaded})
            parts += [{**common, "part": i, "umriss": json.dumps(geo._rings(p), separators=(",", ":"))}
                      for i, p in enumerate(polys, start=1)]
    return regions, parts


def missing_codes(catalog: Any, codes: Iterable[str], years: int = 3) -> dict[str, tuple[int, list[str]]]:
    """Je Eurostat-Tabelle: Zahl der NUTS-Codes der jüngsten Jahre und welche davon keine Fläche haben."""
    import pyarrow.compute as pc

    known, result = set(codes), {}
    if (eurostat.DATABASE,) not in catalog.list_namespaces():
        return result
    for ident in catalog.list_tables(eurostat.DATABASE):
        tbl = catalog.load_table(ident)
        if not {"region_level", "region_code", "year"} <= set(tbl.schema().column_names):
            continue
        data = tbl.scan(selected_fields=("region_level", "region_code", "year")).to_arrow()
        latest = pc.max(data["year"]).as_py()
        if latest is None:
            continue
        data = data.filter(pc.and_(pc.greater(data["year"], latest - years),
                                   pc.starts_with(data["region_level"], "NUTS")))
        used = {c for c in pc.unique(data["region_code"]).to_pylist() if c and not _NO_AREA.match(c)}
        if used:
            result[ident[-1]] = (len(used), sorted(used - known))
    return result


@dataclass
class Result:
    regions: dict[str, int]
    parts: int
    countries: list[str]
    states: list[str]  # nur als ganzer Staat vorhanden
    missing: dict[str, tuple[int, list[str]]] = field(default_factory=dict)


def _eurostat_labels() -> dict[str, str]:
    """Deutsche Namen aus dem letzten Eurostat-Abruf, falls es einen gab."""
    from .storage import RawStore

    try:
        return eurostat.parse_codelist(RawStore().get(eurostat.codelist_key("geo"))[0])
    except Exception as exc:  # Namen sind Beiwerk
        log.warning("Keine Eurostat-Bezeichnungen gefunden (%s), nehme die Namen aus der Karte", type(exc).__name__)
        return {}


def load(path: str | None = None, *, catalog: Any = None, areas: list[Area] | None = None,
         labels: dict[str, str] | None = None) -> Result:
    """Grenzen lesen (Datei oder Webdienst) und beide Tabellen vollständig ersetzen."""
    if areas is None:
        token = (os.environ.get("EUROGEOGRAPHICS_TOKEN") or "").strip()
        if not path and not token:
            raise GeoSourceError("Entweder EUROGEOGRAPHICS_TOKEN in .env setzen oder --datei angeben")
        areas = read_file(path) if path else read_wfs(token)
    if not any(len(a.code) == 5 for a in areas):
        raise GeoSourceError("Keine NUTS-3-Flächen gefunden, nichts geändert")
    log.info("%d Flächen gelesen, fasse zusammen", len(areas))
    if catalog is None:
        from .silver import ensure_warehouse, load_catalog

        ensure_warehouse()
        catalog = load_catalog()
        labels = _eurostat_labels() if labels is None else labels
    regions, parts = build_rows(areas, labels)
    geo.write_tables(catalog, regions, parts, [lv.code for lv in LEVELS], names=TABLES)
    counts = {lv.label: sum(r["region_level"] == lv.code for r in regions) for lv in LEVELS}
    countries = {r["land_code"] for r in regions}
    with_regions = {r["land_code"] for r in regions if r["region_level"] == "NUTS3"}
    return Result(counts, len(parts), sorted(with_regions), sorted(countries - with_regions),
                  missing_codes(catalog, (r["region_code"] for r in regions)))
