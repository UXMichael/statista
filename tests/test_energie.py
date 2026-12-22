import io
import json
from datetime import date, datetime
from urllib.parse import parse_qs

import httpx
import pytest

openpyxl = pytest.importorskip("openpyxl")
pytest.importorskip("pyiceberg")
pytest.importorskip("sqlalchemy")

from statista.energie import EiaClient, EnergieError, OilBulletinClient, parse  # noqa: E402
from statista.ingest import Ingestor  # noqa: E402
from statista.silver import SilverLoader, SilverValidationError, load_catalog  # noqa: E402
from test_eurostat import MemoryState, MemoryStore  # noqa: E402

PAGE = """<html><a href="/document/download/abc_en?filename=Weekly%20prices%20with%20Taxes.xlsx">x</a>
<a href="/document/download/906e_en?filename=Weekly_Oil_Bulletin_Prices_History_maticni_4web.xlsx">Historie</a></html>"""
HISTORY_PATH = "/document/download/906e_en"


def wob_xlsx(sheets=("Prices with taxes", "Prices wo taxes")) -> bytes:
    """Kleine Nachbildung der Historie: Kopf, Bezeichnungen, Einheiten, Wochen, Anmerkungen."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for n, title in enumerate(sheets):
        tag = "with" if "with" in title else "wo"
        ws = wb.create_sheet(title)
        ws.append(["Consumer prices", "CTR", f"EU_price_{tag}_tax_euro95", f"EU_price_{tag}_tax_fuel_oil_1",
                   "CTR", f"DE_price_{tag}_tax_euro95", f"DE_price_{tag}_tax_fuel_oil_1",
                   "CTR", f"GR_price_{tag}_tax_euro95"])
        ws.append([None, None, "Euro-super 95", "Fuel oil", None, "Euro-super 95", "Fuel oil", None, "Euro-super 95"])
        ws.append(["Date", None, "1000 l", "t", None, "1000 l", "t", None, "1000 l"])
        ws.append([datetime(2026, 12, 14), "EU_", 1737.4 - n * 800, 711.8, "DE_", 1925, None, "GR_", 1810])
        ws.append([datetime(2026, 12, 7), "EU_", 1754.2 - n * 800, 749.9, "DE_", 1933, 690, "GR_", "n.a."])
        ws.append([None])
        ws.append(["Notes:", None, None])
        ws.append([None, "EU", "1992-1994"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def wob_client(content=None, page=PAGE, calls=None):
    calls = calls if calls is not None else []

    def handler(request: httpx.Request):
        calls.append(request.url.path)
        if request.url.path.endswith("weekly-oil-bulletin_en"):
            return httpx.Response(200, text=page)
        if request.url.path == HISTORY_PATH:
            return httpx.Response(200, content=wob_xlsx() if content is None else content)
        return httpx.Response(404)

    return OilBulletinClient(transport=httpx.MockTransport(handler))


def test_oil_bulletin_finds_history_link_and_downloads():
    calls = []
    with wob_client(calls=calls) as client:
        assert client.history_url() == f"https://energy.ec.europa.eu{HISTORY_PATH}?filename=" \
                                       "Weekly_Oil_Bulletin_Prices_History_maticni_4web.xlsx"
        [item] = client.changed_tables(date(2026, 1, 1))
        assert item["Code"] == "wob_preise" and item["Updated"] == date.today()
        result = client.tablefile("WOB_PREISE", startyear=1900)  # 1900 = ganze Zeitreihe, erlaubt
        assert result.content[:2] == b"PK" and result.filename == "wob_preise.xlsx"
        with pytest.raises(EnergieError, match="Filter endyear"):
            client.tablefile("wob_preise", endyear=2020)
        with pytest.raises(EnergieError, match="unbekannter Datensatz"):
            client.tablefile("anderes")
    assert calls.count(HISTORY_PATH) == 1


def test_oil_bulletin_without_link_or_excel_is_an_error():
    with wob_client(page="<html>umgebaut</html>") as client, pytest.raises(EnergieError, match="nicht auf der Seite"):
        client.tablefile("wob_preise")
    with wob_client(content=b"<html>Fehler</html>") as client, pytest.raises(EnergieError, match="keine Excel"):
        client.tablefile("wob_preise")


def test_parse_oil_bulletin():
    data = parse("xlsx", wob_xlsx(), "wob_preise").data
    rows = {(r["time"], r["region_code"], r["produkt"], r["steuern"]): r for r in data.to_pylist()}
    # 2 Blätter × (4 + 5) Werte: die leere Zelle DE/fuel_oil_1 am 14.12. fehlt
    assert len(rows) == 18
    de = rows["2026-12-14", "DE", "euro95", "MIT"]
    assert de["value"] == 1925 and de["value_unit"] == "EUR je 1000 l" and de["region_label"] == "Deutschland"
    assert de["region_level"] == "NUTS0" and de["produkt_label"] == "Euro-Super 95 (Tankstelle)"
    assert de["time_code"] == "W" and de["year"] == 2026 and de["row_key"] == "2026-12-14|geo=DE|produkt=euro95|steuern=MIT"
    assert rows["2026-12-07", "DE", "fuel_oil_1", "OHNE"]["value_unit"] == "EUR je t"
    assert rows["2026-12-14", "EU", "euro95", "OHNE"]["value"] == pytest.approx(937.4)
    assert rows["2026-12-14", "EU", "euro95", "MIT"]["region_level"] == "AGGREGAT"
    odd = rows["2026-12-07", "EL", "euro95", "MIT"]  # GR heißt bei Eurostat EL
    assert odd["value"] is None and odd["value_raw"] == "n.a."
    assert ("2026-12-14", "DE", "fuel_oil_1", "MIT") not in rows


def test_parse_oil_bulletin_rejects_changed_layout():
    with pytest.raises(ValueError, match="Prices wo taxes"):
        parse("xlsx", wob_xlsx(sheets=("Prices with taxes",)), "wob_preise")
    with pytest.raises(ValueError, match="nicht lesbar"):
        parse("xlsx", b"PK kaputt", "wob_preise")


def eia_row(day, series, value):
    return {"period": day, "series": series, "series-description": f"{series} Spot Price", "value": value,
            "units": "$/BBL"}


EIA_ROWS = [eia_row("2026-12-14", "RBRTE", "83.1"), eia_row("2026-12-14", "RWTC", "77.5"),
            eia_row("2026-12-15", "RBRTE", "83.33"), eia_row("2026-12-15", "RWTC", None),
            eia_row("2026-12-16", "RBRTE", "84")]


def eia_client(requests, rows=EIA_ROWS, page=2, total=None):
    def handler(request: httpx.Request):
        requests.append(request)
        if request.url.path.endswith("/spt/"):
            return httpx.Response(200, json={"response": {"startPeriod": "1986-01-02", "endPeriod": "2026-12-16"}})
        q = parse_qs(request.url.query.decode())
        offset = int(q["offset"][0])
        return httpx.Response(200, json={"response": {"total": str(total or len(rows)),
                                                      "data": rows[offset:offset + page]}})

    client = EiaClient(api_key="geheim", transport=httpx.MockTransport(handler))
    client.PAGE = page
    return client


def test_eia_pages_through_all_rows_and_keeps_key_out_of_url():
    requests = []
    with eia_client(requests) as client:
        [item] = client.changed_tables(date(2026, 1, 1))
        assert item == {"Code": "rohoel_spot", "Content": EiaClient.DATASETS["rohoel_spot"][0], "Time": "1986–2026",
                        "Updated": date(2026, 12, 16), "ValueCount": None}
        result = client.tablefile("rohoel_spot", startyear=2026, endyear="2026")
    body = json.loads(result.content)
    assert body["data"] == EIA_ROWS and result.filename == "rohoel_spot.json"
    data_requests = [r for r in requests if r.url.path.endswith("/data/")]
    assert [parse_qs(r.url.query.decode())["offset"] for r in data_requests] == [["0"], ["2"], ["4"]]
    q = parse_qs(data_requests[0].url.query.decode())
    assert q["facets[series][]"] == ["RBRTE", "RWTC"] and q["start"] == ["2026-01-01"] and q["end"] == ["2026-12-31"]
    assert all(r.headers["X-Api-Key"] == "geheim" and "geheim" not in str(r.url) for r in requests)


def test_eia_errors():
    with eia_client([], total=9) as client, pytest.raises(EnergieError, match="5 statt 9"):
        client.tablefile("rohoel_spot")
    with eia_client([]) as client:
        with pytest.raises(EnergieError, match="Filter timeslices"):
            client.tablefile("rohoel_spot", timeslices=3)
        with pytest.raises(EnergieError, match="Jahreszahl"):
            client.tablefile("rohoel_spot", startyear="neunzehn")



@pytest.mark.parametrize("response, api_key, message", [
    (httpx.Response(403, text="<HTML><TITLE>Access Denied</TITLE></HTML>"), "x", "Firewall der EIA"),
    (httpx.Response(429, json={"error": {"code": "OVER_RATE_LIMIT"}}), None, "eigenen Schlüssel"),
    (httpx.Response(403, json={"error": {"code": "API_KEY_INVALID"}}), "x", "Schlüssel ungültig"),
    (httpx.Response(403, text="x", headers={"X-Ratelimit-Remaining": "0"}), "x", "Abruflimit"),
    (httpx.Response(404, text="weg"), "x", "HTTP 404 Not Found"),
])
def test_eia_error_messages(response, api_key, message):
    with EiaClient(api_key=api_key, transport=httpx.MockTransport(lambda r: response)) as client:
        with pytest.raises(EnergieError, match=message) as exc:  # auch 429 sofort, ohne Wiederholung
            client.catalog_items()
    assert exc.value.code == response.status_code
    assert api_key != "x" or "eigenen Schlüssel" not in str(exc.value)


def test_failing_source_does_not_stop_the_run():
    store, state = MemoryStore(), MemoryState()

    def blocked(request):
        return httpx.Response(403, text="<HTML>Access Denied</HTML>")

    factory = {"eia": lambda: EiaClient(api_key="x", transport=httpx.MockTransport(blocked)),
               "oilbulletin": lambda: wob_client()}
    stats = Ingestor(store, state, sleep=lambda s: None).run(
        ["eia", "oilbulletin"], date(2026, 9, 1), client_factory=lambda db: factory[db](),
        intervals={"oilbulletin": 0, "eia": 0})
    assert (stats["eia"].failed, stats["oilbulletin"].ok) == (1, 1)
    assert "Firewall" in stats["eia"].failures[0]


def test_parse_eia():
    with eia_client([]) as client:
        content = client.tablefile("rohoel_spot").content
    data = parse("eiajson", content, "rohoel_spot").data
    assert "region_code" not in data.column_names
    rows = {(r["time"], r["reihe"]): r for r in data.to_pylist()}
    brent = rows["2026-12-15", "RBRTE"]
    assert brent["value"] == 83.33 and brent["value_unit"] == "US-Dollar je Barrel"
    assert brent["reihe_label"] == "Brent (Nordsee), Spotpreis FOB" and brent["time_code"] == "D"
    assert rows["2026-12-15", "RWTC"]["value"] is None
    with pytest.raises(ValueError, match="keine EIA-Datei"):
        parse("eiajson", b"{}", "rohoel_spot")
    with pytest.raises(SilverValidationError, match="gleicher Merkmalskombination"):
        dup = json.dumps({"series": {}, "data": [EIA_ROWS[0], EIA_ROWS[0]]}).encode()
        parse("eiajson", dup, "rohoel_spot")


def test_import_to_iceberg_end_to_end(tmp_path):
    store, state = MemoryStore(), MemoryState()
    factory = {"oilbulletin": lambda: wob_client(), "eia": lambda: eia_client([])}
    stats = Ingestor(store, state, sleep=lambda s: None).run(
        ["oilbulletin", "eia"], date(2026, 9, 1), client_factory=lambda db: factory[db](),
        intervals={"oilbulletin": 0, "eia": 0})
    assert {db: (s.ok, s.failed) for db, s in stats.items()} == {"oilbulletin": (1, 0), "eia": (1, 0)}
    keys = [r["s3_key"] for r in state.rows]
    assert keys[0].startswith("oilbulletin/wob_preise/wob_preise/") and keys[0].endswith("/wob_preise.xlsx")
    assert keys[1].startswith("eia/rohoel_spot/rohoel_spot/") and keys[1].endswith("/rohoel_spot.json")

    catalog = load_catalog({"uri": f"sqlite:///{tmp_path}/cat.db", "warehouse": f"file://{tmp_path}/wh"})
    loaded = SilverLoader(store, state, catalog).run()
    assert (loaded.ok, loaded.failed) == (2, 0), loaded.failures
    wob = catalog.load_table("oilbulletin.wob_preise").scan().to_arrow().to_pylist()
    assert len(wob) == 18 and {r["source_database"] for r in wob} == {"oilbulletin"}
    assert wob[0]["statistic_label"].startswith("Weekly Oil Bulletin")
    eia = catalog.load_table("eia.rohoel_spot").scan().to_arrow()
    assert eia.num_rows == 5
