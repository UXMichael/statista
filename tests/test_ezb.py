from datetime import date
from urllib.parse import parse_qs

import httpx
import pytest

pytest.importorskip("pyiceberg")
pytest.importorskip("sqlalchemy")

from statista.basis import QuelleError  # noqa: E402
from statista.ezb import DATASETS, EzbClient, parse  # noqa: E402
from statista.ingest import Ingestor  # noqa: E402
from statista.silver import SilverLoader, SilverValidationError, load_catalog  # noqa: E402
from test_eurostat import MemoryState, MemoryStore  # noqa: E402

HEAD = "KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE"
DAILY = "\n".join([HEAD,
                   "EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2026-12-18,1.0412",
                   "EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2026-12-21,1.0398",
                   "EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2026-12-25,",  # Feiertag
                   "EXR.D.CHF.EUR.SP00.A,D,CHF,EUR,SP00,A,2026-12-21,0.9311",
                   "EXR.D.XYZ.EUR.SP00.A,D,XYZ,EUR,SP00,A,2026-12-21,7"]) + "\n"


def make_client(requests, body=DAILY):
    def handler(request: httpx.Request):
        requests.append(request)
        q = parse_qs(request.url.query.decode())
        if q.get("lastNObservations") == ["1"]:
            freq = request.url.path.split("/EXR/")[1][0]
            period = "2026-12-21" if freq == "D" else "2026-11"
            return httpx.Response(200, text=f"{HEAD}\nEXR.{freq}.USD.EUR.SP00.A,{freq},USD,EUR,SP00,A,{period},1.04\n")
        return httpx.Response(200, text=body)

    return EzbClient(transport=httpx.MockTransport(handler))


def test_catalog_uses_latest_usd_value():
    requests = []
    with make_client(requests) as client:
        items = {i["Code"]: i for i in client.changed_tables(date(2026, 1, 1))}
    assert items["eurokurse_taeglich"]["Updated"] == date(2026, 12, 21)
    assert items["eurokurse_monatlich"]["Updated"] == date(2026, 11, 1)
    assert items["eurokurse_taeglich"]["Time"] == "1999–2026"
    assert [r.url.path.rsplit("/", 1)[1] for r in requests] == ["D.USD.EUR.SP00.A", "M.USD.EUR.SP00.A"]


def test_tablefile_filters_and_errors():
    requests = []
    with make_client(requests) as client:
        result = client.tablefile("EUROKURSE_TAEGLICH", startyear=2020, endyear="2026")
        assert result.content.decode() == DAILY and result.filename == "eurokurse_taeglich.csv"
        q = parse_qs(requests[-1].url.query.decode())
        assert requests[-1].url.path.endswith("/data/EXR/D..EUR.SP00.A")
        assert (q["detail"], q["startPeriod"], q["endPeriod"]) == (["dataonly"], ["2020"], ["2026"])
        client.tablefile("eurokurse_monatlich", startyear=1900)  # 1900 = ganze Zeitreihe
        assert "startPeriod" not in parse_qs(requests[-1].url.query.decode())
        with pytest.raises(QuelleError, match="Filter timeslices"):
            client.tablefile("eurokurse_taeglich", timeslices=2)
        with pytest.raises(QuelleError, match="unbekannter Datensatz"):
            client.tablefile("aktien")
    with make_client([], body="<html>Wartung</html>") as client, pytest.raises(QuelleError, match="keine CSV"):
        client.tablefile("eurokurse_taeglich")


def test_parse():
    data = parse(DAILY.encode(), "eurokurse_taeglich").data
    rows = {(r["time"], r["waehrung"]): r for r in data.to_pylist()}
    assert len(rows) == 4  # Feiertag ohne Wert fällt weg
    usd = rows["2026-12-21", "USD"]
    assert usd["value"] == 1.0398 and usd["value_raw"] == "1.0398" and usd["value_unit"] == "USD je 1 EUR"
    assert usd["waehrung_label"] == "US-Dollar" and usd["time_code"] == "D" and usd["year"] == 2026
    assert usd["statistic_label"] == DATASETS["eurokurse_taeglich"][0] and "region_code" not in data.column_names
    assert rows["2026-12-21", "XYZ"]["waehrung_label"] is None  # unbekannte Währung: nur Code
    with pytest.raises(SilverValidationError, match="keine EZB-Datei"):
        parse(b"a,b\n1,2\n", "eurokurse_taeglich")


def test_import_to_iceberg_end_to_end(tmp_path):
    store, state = MemoryStore(), MemoryState()
    stats = Ingestor(store, state, sleep=lambda s: None).run(
        ["ezb"], date(2026, 9, 1), client_factory=lambda db: make_client([]), intervals={"ezb": 0})["ezb"]
    assert (stats.ok, stats.failed) == (2, 0)
    keys = sorted(r["s3_key"] for r in state.rows)
    assert keys[0].startswith("ezb/eurokurse_monatlich/") and keys[1].endswith("/eurokurse_taeglich.csv")
    catalog = load_catalog({"uri": f"sqlite:///{tmp_path}/cat.db", "warehouse": f"file://{tmp_path}/wh"})
    loaded = SilverLoader(store, state, catalog).run()
    assert (loaded.ok, loaded.failed) == (2, 0), loaded.failures
    rows = catalog.load_table("ezb.eurokurse_taeglich").scan().to_arrow().to_pylist()
    assert len(rows) == 4 and {r["source_database"] for r in rows} == {"ezb"}
