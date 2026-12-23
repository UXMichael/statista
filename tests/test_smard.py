import json
from datetime import datetime

import httpx
import pytest

pytest.importorskip("pyarrow")

from statista import smard  # noqa: E402
from statista.basis import QuelleError  # noqa: E402
from statista.live import LiveData  # noqa: E402

TZ = smard.TZ
H = 3_600_000


def ms(*args):
    return int(datetime(*args, tzinfo=TZ).timestamp() * 1000)


def fake_series(filter_id, resolution):
    """Je Reihe zwei Abschnitte; Werte hängen vom Filter ab, Kernenergie (1224) ist leer."""
    if resolution == "day":
        starts = [ms(2025, 1, 1), ms(2026, 1, 1)]
        points = {starts[0]: [[ms(2025, 12, 31), 80.0]], starts[1]: [[ms(2026, 12, 21), 90.0 + filter_id % 7],
                                                                      [ms(2026, 12, 22), None]]}
    else:
        step = 900_000 if resolution == "quarterhour" else H
        starts = [ms(2026, 12, 14), ms(2026, 12, 21)]
        week = [[starts[1] + i * step, float(filter_id % 50 + i % 4)] for i in range(7 * 24 * H // step)]
        if filter_id == 410:  # Netzlast hängt eine Viertelstunde hinterher, wie bei SMARD üblich
            week = week[:-1]
        points = {starts[0]: [[ms(2026, 12, 20, 23), 70.0]], starts[1]: week}
    if filter_id == 1224:
        points = {s: [[p[0], None] for p in pts] for s, pts in points.items()}
    return starts, points


def make_client(requests):
    def handler(request: httpx.Request):
        requests.append(request)
        path = request.url.path.split("/chart_data/")[1]
        filter_id, region, name = path.split("/")
        if filter_id == "999":
            return httpx.Response(404)
        if name.startswith("index_"):
            starts, _ = fake_series(int(filter_id), name[6:-5])
            return httpx.Response(200, json={"timestamps": starts})
        _, resolution, start = name[:-5].rsplit("_", 2)
        starts, points = fake_series(int(filter_id), resolution)
        return httpx.Response(200, json={"meta_data": {"version": 1, "created": ms(2026, 12, 22, 12)},
                                         "series": points[int(start)]})

    return smard.SmardClient(transport=httpx.MockTransport(handler), pause=0)


def test_series_reads_only_needed_chunks():
    requests = []
    with make_client(requests) as client:
        points = client.series(4169, "DE-LU", "hour", ms(2026, 12, 21), ms(2026, 12, 22))
    assert len(points) == 24 and points[0][0] == ms(2026, 12, 21)
    names = [r.url.path.rsplit("/", 1)[1] for r in requests]
    assert names == ["index_hour.json", f"4169_DE-LU_hour_{ms(2026, 12, 21)}.json"]


def test_catalog_and_tablefile():
    requests = []
    with make_client(requests) as client:
        items = {i["Code"]: i for i in client.catalog_items()}
        assert set(items) == set(smard.DATASETS)
        assert str(items["strompreise_taeglich"]["Updated"]) == "2026-12-22"
        result = client.tablefile("STROMPREISE_TAEGLICH", startyear=2026)
        with pytest.raises(QuelleError, match="Filter timeslices"):
            client.tablefile("strompreise_taeglich", timeslices=2)
        with pytest.raises(QuelleError, match="unbekannter Datensatz"):
            client.tablefile("gibtsnicht")
    body = json.loads(result.content)
    assert result.filename == "strompreise_taeglich.json"
    assert len(body["series"]) == len(smard.PRICE_ZONES)
    de = next(s for s in body["series"] if s["code"] == "DE-LU")
    assert de["points"] == [[ms(2026, 12, 21), 90.0 + 4169 % 7]]  # 2025 und leere Werte fallen weg

    data = smard.parse(result.content, "strompreise_taeglich").data.to_pylist()
    row = next(r for r in data if r["gebotszone"] == "SE4")
    assert (row["time"], row["value_unit"], row["gebotszone_label"]) == ("2026-12-21", "EUR je MWh", "Schweden 4 (Süd)")
    assert row["time_code"] == "D" and "region_code" not in row


def test_parse_mix_hourly_keeps_offset():
    requests = []
    with make_client(requests) as client:
        content = client.tablefile("strompreise_stuendlich", startyear=2026).content
        mix = client.tablefile("strommix_taeglich").content
    rows = smard.parse(content, "strompreise_stuendlich").data.to_pylist()
    assert rows[0]["time"].endswith("+01:00") and rows[0]["time_code"] == "H"
    mix_rows = smard.parse(mix, "strommix_taeglich").data.to_pylist()
    pv = next(r for r in mix_rows if r["kennzahl"] == "photovoltaik" and r["time"] == "2026-12-21")
    assert (pv["bereich"], pv["bereich_label"], pv["region_code"]) == ("erzeugung_erneuerbar", "Erzeugung erneuerbar", "DE")
    assert not any(r["kennzahl"] == "kernenergie" for r in mix_rows)
    assert smard.local_time(ms(2026, 10, 25, 2), "hour") != smard.local_time(ms(2026, 10, 25, 2) + H, "hour")


def test_live_power_panels_and_cache():
    requests = []
    now = [ms(2026, 12, 21, 10, 7) / 1000]
    live = LiveData(smard_factory=lambda: make_client(requests), clock=lambda: now[0])
    price = live.get("strompreis", "DE-LU")
    assert price["ok"] and price["daten"]["aufloesung"] == "quarterhour"
    d = price["daten"]
    assert d["jetzt"] == 4169 % 50 + (10 * 4) % 4  # Viertelstunde 10:00–10:15
    assert d["morgen"] is not None and d["heute"]["min"] <= d["heute"]["max"]
    calls = len(requests)
    assert live.get("strompreis", "DE-LU") is price and len(requests) == calls  # gepuffert
    now[0] += 601
    live.get("strompreis", "DE-LU")
    assert len(requests) > calls

    mix = live.get("strommix")["daten"]
    assert "kernenergie" not in {q["code"] for q in mix["quellen"]}
    assert 0 < mix["anteil_erneuerbar"] < 1 and mix["netzlast_mw"] == (410 % 50 + 2) * 4  # letzte Viertelstunde mit Netzlast
    assert mix["verlauf"] and len(mix["verlauf"][0]) == 4


def test_live_keeps_last_good_value_on_error():
    calls = {"n": 0}

    class Broken:
        def __enter__(self):
            calls["n"] += 1
            if calls["n"] > 1:
                raise httpx.ConnectError("weg")
            return make_client([])

        def __exit__(self, *exc):
            return False

    now = [ms(2026, 12, 21, 10) / 1000]
    live = LiveData(smard_factory=Broken, clock=lambda: now[0])
    good = live.get("strompreis")
    now[0] += 3600
    bad = live.get("strompreis")
    assert not bad["ok"] and "weg" in bad["fehler"] and bad["daten"] == good["daten"]
    assert bad["abgerufen"] == good["abgerufen"]
    with pytest.raises(KeyError):
        live.get("gibtsnicht")


def test_ingest_and_silver(tmp_path):
    pytest.importorskip("pyiceberg")
    pytest.importorskip("sqlalchemy")
    from datetime import date

    from statista.ingest import Ingestor
    from statista.silver import SilverLoader, load_catalog
    from test_eurostat import MemoryState, MemoryStore

    store, state = MemoryStore(), MemoryState()
    stats = Ingestor(store, state, sleep=lambda s: None).run(
        ["smard"], date(2026, 9, 1), selection="strompreise_taeglich,strommix_taeglich",
        client_factory=lambda db: make_client([]), intervals={"smard": 0})["smard"]
    assert (stats.ok, stats.failed) == (2, 0), stats.failures
    assert all(r["s3_key"].endswith(".json") for r in state.rows)
    catalog = load_catalog({"uri": f"sqlite:///{tmp_path}/cat.db", "warehouse": f"file://{tmp_path}/wh"})
    loaded = SilverLoader(store, state, catalog).run()
    assert (loaded.ok, loaded.failed) == (2, 0), loaded.failures
    rows = catalog.load_table("smard.strompreise_taeglich").scan().to_arrow().to_pylist()
    assert {r["gebotszone"] for r in rows} == {c for c, _ in smard.PRICE_ZONES.values()}
    assert catalog.load_table("smard.strommix_taeglich").scan().to_arrow().num_rows > 0
