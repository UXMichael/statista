import json
import logging
import sqlite3
import struct
import zipfile

import httpx
import pytest

pytest.importorskip("pyiceberg")
pytest.importorskip("sqlalchemy")
shapely = pytest.importorskip("shapely")

from shapely.geometry import box, mapping  # noqa: E402

from statista import geo_europa as ge  # noqa: E402
from statista.cli import main  # noqa: E402
from statista.silver import load_catalog  # noqa: E402

SECRET = "geheimer-schluessel"
ROWS = [  # Code, Name, TAA, Fläche
    ("DE254", "Nürnberg", 2, box(11, 49, 12, 50)),
    ("DE255", "Schwabach", 2, box(12, 49, 13, 50)),
    ("DE111", "Stuttgart", 2, box(9, 48, 10, 49)),
    ("DE111", "Stuttgart", 2, box(9, 47.9, 9.01, 47.91)),  # winzige Teilfläche
    ("DE111", "Stuttgart", 7, box(7, 48, 8, 49)),  # See
    ("FR101", "Paris", 2, box(2, 48, 3, 49)),
    ("UNK", "ohne NUTS", 2, box(30, 50, 31, 51)),
]


def gpkg_blob(geom, envelope=True):
    head = b"GP" + bytes([0, 1 | (1 << 1 if envelope else 0)]) + struct.pack("<i", 4258)
    if envelope:
        x0, y0, x1, y1 = geom.bounds
        head += struct.pack("<4d", x0, x1, y0, y1)
    return head + shapely.to_wkb(geom)


@pytest.fixture
def gpkg(tmp_path):
    path = tmp_path / "EGM mit Leerzeichen.gpkg"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE gpkg_geometry_columns (table_name, column_name)")
    db.execute("INSERT INTO gpkg_geometry_columns VALUES ('RoadL', 'geom'), ('NUTS_3', 'SHAPE')")
    db.execute("CREATE TABLE NUTS_3 (id INTEGER PRIMARY KEY, SHAPE BLOB, NUTS_CODE, NUTS_LABEL, TAA)")
    db.executemany("INSERT INTO NUTS_3 (NUTS_CODE, NUTS_LABEL, TAA, SHAPE) VALUES (?, ?, ?, ?)",
                   [(c, n, t, gpkg_blob(g, i % 2 == 0)) for i, (c, n, t, g) in enumerate(ROWS)])
    db.commit()
    db.close()
    return path


@pytest.fixture
def catalog(tmp_path):
    return load_catalog({"uri": f"sqlite:///{tmp_path}/cat.db", "warehouse": f"file://{tmp_path}/wh"})


def wfs(calls=None, limit=None, swap=False, handler=None):
    feats = [{"type": "Feature", "properties": {"nuts_code": c, "nuts_label": n, "taa": t},
              "geometry": mapping(shapely.transform(g, lambda xy: xy[:, ::-1]) if swap else g)} for c, n, t, g in ROWS]

    def default(request):
        p = request.url.params
        (calls if calls is not None else []).append(dict(p))
        if p["REQUEST"] == "GetCapabilities":
            return httpx.Response(200, text="<w:Name>ome:erm_wfs_nuts_3</w:Name><w:Name>ome:egm_wfs_nuts_3</w:Name>")
        start = int(p.get("STARTINDEX", 0))
        return httpx.Response(200, json={"features": feats[start:start + (limit or 99)], "numberMatched": len(feats)})

    return httpx.Client(transport=httpx.MockTransport(handler or default))


def test_file_and_zip_give_land_areas_with_nuts_code(gpkg, tmp_path):
    areas = ge.read_file(gpkg)
    assert [a.code for a in areas] == ["DE254", "DE255", "DE111", "DE111", "FR101"]
    assert areas[0].geometry.equals(ROWS[0][3]) and areas[1].geometry.equals(ROWS[1][3])
    packed = tmp_path / "egm.zip"
    with zipfile.ZipFile(packed, "w") as zf:
        zf.write(gpkg, "data/EGM.gpkg")
    assert len(ge.read_file(packed)) == 5


def test_file_errors(tmp_path):
    with pytest.raises(ge.GeoSourceError, match="nicht gefunden"):
        ge.read_file(tmp_path / "fehlt.gpkg")
    (tmp_path / "x.gpkg").write_bytes(b"kein sqlite" * 100)
    with pytest.raises(ge.GeoSourceError, match="kein lesbares"):
        ge.read_file(tmp_path / "x.gpkg")


def test_wfs_pages_until_complete():
    calls = []
    areas = ge.read_wfs(SECRET, http=wfs(calls, limit=3))
    assert len(areas) == 5 and all(c["token"] == SECRET for c in calls)
    assert calls[1]["TYPENAMES"] == "ome:egm_wfs_nuts_3"
    assert [c.get("STARTINDEX") for c in calls[1:]] == [None, "3", "6"]


def test_levels_names_and_swapped_axes():
    regions, parts = ge.build_rows(ge.read_wfs(SECRET, http=wfs(swap=True)), {"DE": "Deutschland", "DE2": "Bayern"})
    by = {r["region_code"]: r for r in regions}
    assert set(by) == {"DE", "FR", "DE1", "DE2", "FR1", "DE11", "DE25", "FR10", "DE111", "DE254", "DE255", "FR101"}
    assert {r["region_level"] for r in regions} == {"NUTS0", "NUTS1", "NUTS2", "NUTS3"}
    assert by["DE"]["region_name"] == "Deutschland" and by["DE254"]["region_name"] == "Nürnberg"
    assert by["DE25"]["region_name"] == "DE25"  # kein Name bekannt
    assert 11 <= by["DE254"]["lon"] <= 12 and 49 <= by["DE254"]["lat"] <= 50
    # Nachbarn zu einer Fläche verschmolzen, winzige Teilfläche entfällt
    assert json.loads(by["DE25"]["geometry"])["type"] == "Polygon"
    assert [p["part"] for p in parts if p["region_code"] == "DE111"] == [1]
    assert by["DE25"]["area_km2"] == pytest.approx(by["DE254"]["area_km2"] + by["DE255"]["area_km2"], rel=0.01)
    assert by["DE"]["source"] == "© EuroGeographics 2026"


def test_simplified_neighbours_share_their_border():
    import math

    wave = [(11 + 0.002 * math.sin(i), 49 + i / 200) for i in range(201)]
    left = shapely.Polygon([(10, 49), *wave, (10, 50)])
    right = shapely.Polygon([(12, 49), *wave, (12, 50)])
    regions, _ = ge.build_rows([ge.Area("DE254", "a", left), ge.Area("DE255", "b", right)])
    a, b = (shapely.geometry.shape(json.loads(r["geometry"])) for r in regions if r["region_level"] == "NUTS3")
    assert len(a.exterior.coords) < 100  # wirklich vereinfacht
    assert a.intersection(b).area < 1e-9 and shapely.union(a, b).geom_type == "Polygon"


def test_load_replaces_tables_and_reports_unmatched_codes(catalog):
    import pyarrow as pa

    areas = ge.read_wfs(SECRET, http=wfs())
    catalog.create_namespace("eurostat")
    data = pa.table({"region_level": ["NUTS2", "NUTS2", "NUTS2", "AGGREGAT"], "year": [2024, 2024, 2010, 2024],
                     "region_code": ["DE25", "XX11", "ALT1", "EU27_2020"]})
    catalog.create_table("eurostat.nama_10r_2gdp", schema=data.schema).append(data)
    ge.load(catalog=catalog, areas=areas)
    result = ge.load(catalog=catalog, areas=areas)
    assert result.regions == {"Staaten": 2, "NUTS 1": 3, "NUTS 2": 3, "NUTS 3": 4} and result.countries == ["DE", "FR"]
    assert result.missing == {"nama_10r_2gdp": (2, ["XX11"])}  # alte Codes (2010) zählen nicht
    assert catalog.load_table("geo.europa").scan().to_arrow().num_rows == 12
    assert catalog.load_table("geo.europa_flaechen").scan().to_arrow().num_rows == result.parts
    with pytest.raises(ge.GeoSourceError, match="nichts geändert"):
        ge.load(catalog=catalog, areas=[])


@pytest.mark.parametrize("answer,match", [
    (httpx.Response(403, text=f"token={SECRET}"), "Schlüssel ab"),
    (httpx.Response(500, text=SECRET), "HTTP 500"),
    (httpx.Response(200, text=f"<ows:ExceptionText>Bad token {SECRET}</ows:ExceptionText>"), "Bad token"),
    (None, "nicht erreichbar"),
])
def test_token_never_leaks(answer, match, caplog):
    def handler(request):
        if answer is None:
            raise httpx.ConnectError(f"failed {request.url}", request=request)
        return answer

    import traceback

    caplog.set_level(logging.INFO, logger="statista")
    with pytest.raises(ge.GeoSourceError, match=match) as err:
        ge.read_wfs(SECRET, http=wfs(handler=handler))
    assert SECRET not in "".join(traceback.format_exception(err.value)) and SECRET not in caplog.text


def test_cli_without_source_explains_what_to_do(monkeypatch, capsys):
    monkeypatch.delenv("EUROGEOGRAPHICS_TOKEN", raising=False)
    assert main(["geo", "--europa"]) == 1
    assert "EUROGEOGRAPHICS_TOKEN" in capsys.readouterr().err
