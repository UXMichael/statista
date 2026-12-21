import json

import pytest

pytest.importorskip("pyiceberg")
pytest.importorskip("sqlalchemy")
pytest.importorskip("shapely")

from statista import geo  # noqa: E402
from statista.silver import load_catalog  # noqa: E402


def square(x, y, d=0.1, latlon=False):
    ring = [[x, y], [x + d, y], [x + d, y + d], [x, y + d], [x, y]]
    if latlon:
        ring = [[b, a] for a, b in ring]
    return {"type": "Polygon", "coordinates": [ring]}


def feature(ags, gen, geometry, gf=4, bez="Landkreis"):
    return {"type": "Feature", "geometry": geometry,
            "properties": {"AGS": ags, "GEN": gen, "BEZ": bez, "GF": gf}}


KREISE = [
    feature("09564", "Nürnberg", square(11.0, 49.4), bez="Kreisfreie Stadt"),
    # Exklave: zweite Fläche desselben Kreises
    feature("09175", "Ebersberg", square(11.9, 48.0)),
    feature("09175", "Ebersberg", square(12.2, 48.0)),
    # Gewässerfläche (gf=2) wird verworfen
    feature("08335", "Konstanz (See)", square(9.2, 47.6), gf=2),
    feature("08335", "Konstanz", square(9.0, 47.7)),
]


@pytest.fixture
def catalog(tmp_path):
    return load_catalog({"uri": f"sqlite:///{tmp_path}/cat.db", "warehouse": f"file://{tmp_path}/wh"})


def test_build_rows_merges_and_filters_land():
    regions, parts = geo.build_rows(geo.LEVELS["KREISE"], KREISE, "01.01.2026")
    by_code = {r["region_code"]: r for r in regions}
    assert sorted(by_code) == ["08335", "09175", "09564"]
    assert by_code["09564"]["region_type"] == "Kreisfreie Stadt"
    assert by_code["09175"]["land_code"] == "09"
    assert json.loads(by_code["09175"]["geometry"])["type"] == "MultiPolygon"
    assert [p["part"] for p in parts if p["region_code"] == "09175"] == [1, 2]
    # Konstanz nur mit Landfläche
    assert 47.7 <= by_code["08335"]["lat"] <= 47.8
    # Fläche: 0.1° x 0.1° bei 49.4° Breite ≈ 81 km²
    assert 70 < by_code["09564"]["area_km2"] < 90
    rings = json.loads(parts[0]["umriss"])
    assert isinstance(rings[0][0], list) and len(rings[0][0]) == 2


def test_latlon_order_is_corrected():
    regions, _ = geo.build_rows(geo.LEVELS["DLAND"], [feature("09", "Bayern", square(11.0, 49.0, latlon=True))],
                                "01.01.2026")
    r = regions[0]
    assert 11.0 <= r["lon"] <= 11.1 and 49.0 <= r["lat"] <= 49.1
    assert r["iso_3166_2"] == "DE-BY"


def test_germany_level_uses_dg():
    regions, _ = geo.build_rows(geo.LEVELS["DINSG"], [feature("", "Deutschland", square(10, 50))], "x")
    assert regions[0]["region_code"] == "DG" and regions[0]["land_code"] is None


def test_load_writes_and_replaces_levels(catalog):
    data = {"KREISE": KREISE, "DLAND": [feature("09", "Bayern", square(11.0, 49.0, d=1))]}
    res = geo.load(["DLAND", "KREISE"], catalog=catalog, fetch=lambda lv: data[lv.code])
    assert res.regions == {"DLAND": 1, "KREISE": 3}
    t = catalog.load_table("geo.regionen").scan().to_arrow()
    assert t.num_rows == 4
    # Nur Kreise neu laden: Länder bleiben, Kreise werden ersetzt
    data["KREISE"] = KREISE[:1]
    geo.load(["KREISE"], catalog=catalog, fetch=lambda lv: data[lv.code])
    t = catalog.load_table("geo.regionen").scan().to_arrow().to_pylist()
    assert sorted(r["region_code"] for r in t) == ["09", "09564"]
    parts = catalog.load_table("geo.regionen_flaechen").scan().to_arrow()
    assert parts.num_rows == 2


def test_unknown_level():
    with pytest.raises(ValueError):
        geo.load(["XYZ"], catalog=object())


def test_fetch_layer_per_land_with_fallback():
    import httpx

    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        if "FILTER" in request.url.params:
            return httpx.Response(400, text="filter not supported")
        return httpx.Response(200, json={"features": [feature("09564000", "Nürnberg", square(11, 49.4))]})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    feats = geo.fetch_layer(geo.LEVELS["GEMEINDE"], http=http)
    assert len(feats) == 1 and len(calls) == 2
    assert calls[0]["TYPENAMES"] == "vg250:vg250_gem" and calls[0]["SRSNAME"] == "EPSG:4326"
    feats = geo.fetch_layer(geo.LEVELS["KREISE"], http=http)
    assert len(feats) == 1 and "FILTER" not in calls[-1]
