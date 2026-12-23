import gzip
import json
from datetime import date
from urllib.parse import parse_qs

import httpx
import pytest

pytest.importorskip("pyiceberg")
pytest.importorskip("sqlalchemy")

from statista.basis import QuelleError  # noqa: E402
from statista.bundesbank import DATASETS, LAENDER, BundesbankClient, InVorbereitung, _unit, parse  # noqa: E402
from statista.ingest import Ingestor  # noqa: E402
from statista.silver import SilverLoader, SilverValidationError, load_catalog  # noqa: E402
from test_eurostat import MemoryState, MemoryStore  # noqa: E402

TAIL = "TIME_PERIOD;OBS_VALUE;BBK_ID;BBK_UNIT;BBK_UNIT_MULT;BBK_TITLE;BBK_COMM_SRC;OBS_STATUS"
ZINS = "BBIM1.M.DE.B.A2C.A.R.A.2250.EUR.N"
ZINSEN = f"""\ufeffBBK_STD_FREQ;BBK_IRM_DATA_TYPE;BBK_IRM_BUS_COV;{TAIL}
M;R;N;2026-09;4.21;{ZINS};% p.a.;0;Effektivzinssätze Banken DE / Neugeschäft / Wohnungsbaukredite;;
M;R;N;2026-10;4.26;{ZINS};% p.a.;0;Effektivzinssätze Banken DE / Neugeschäft / Wohnungsbaukredite;;P
M;B;N;2026-10;18402;BBIM1.VOL;EURO;6;"Volumen
mit Umbruch; und Semikolon";;P
M;B;N;2015-01;;BBIM1.GEHEIM;EURO;6;Geheim;;Q
"""
IMMO = f"""BBK_STD_FREQ;BBK_DORE_AGS;BBK_DORE_SUPPLIER;{TAIL}
Q;DE;GIP;2026-Q3;92.1;BBDR1.Q.DE;2025 = 100;0;Gewerbeimmobilienpreisindex / Insgesamt / Deutschland / Geglättet;vdpResearch;
"""
MAUT = f"""BBK_STD_FREQ;BBK_STD_ADJUSTMENT;{TAIL}
D;Y;2026-12-12;97.2;BBDE1.D.Y;2021=100;0;Mautfahrzeuge;;
"""
WAI = f"""BBK_STD_FREQ;{TAIL}
W;2026-W51;0.8697;BBDE1.W;Prozent;0;Wöchentlicher Aktivitätsindex;;
"""
LAND = f"""BBK_STD_FREQ;{TAIL}
Q;2024-Q4;782.237;BBBK7.Q.OEAI01H;Euro;9;Einlagen / insgesamt / Alle Bankengruppen / Bayern;;
Q;2024-Q4;650.5;BBBK7.Q.OEAI01G;Euro;9;Einlagen / insgesamt / Alle Bankengruppen / Baden-Württemberg;;
"""


def body_for(request):
    path = request.url.path
    if path.endswith("/tsIdList"):
        return LAND
    if "/BBDR1/" in path:
        return IMMO if "/Q." in path else IMMO.replace("Q;DE", "A;DE").replace("2026-Q3", "2025")
    if "/BBDE1/" in path:
        return WAI if "/W." in path else MAUT
    return ZINSEN


def make_client(requests, status=200, body=None):
    def handler(request: httpx.Request):
        requests.append(request)
        return httpx.Response(status, text=body if body is not None else body_for(request))

    return BundesbankClient(transport=httpx.MockTransport(handler))


def test_catalog_needs_no_request():
    requests = []
    with make_client(requests) as client:
        items = client.changed_tables(date(2026, 1, 1))
        assert [i["Code"] for i in client.tables("immobilien*")] == ["immobilienpreise_quartal",
                                                                     "immobilienpreise_jaehrlich"]
    assert {i["Code"] for i in items} == set(DATASETS) and not requests
    assert {i["Updated"] for i in items} == {date.today()}


@pytest.mark.parametrize(("name", "path", "start", "end"), [
    ("bankzinsen_monatlich", "/data/BBIM1/M.........", "2020", "2026"),
    ("immobilienpreise_quartal", "/data/BBDR1/Q.......", "2020", "2026"),
    ("immobilienpreise_jaehrlich", "/data/BBDR1/A.......", "2020", "2026"),
    ("aktivitaetsindex_woechentlich", "/data/BBDE1/W.DE.Y.WAI.A2N400000.A.N.R00.A", "2020-W01", "2026-W53"),
    ("lkw_maut_taeglich", "/data/BBDE1/D.DE..UC01.P2XH49800.W.C.I21.A", "2020-01-01", "2026-12-31"),
    ("bankstatistik_laender", "/data/tsIdList", "2020-Q1", "2026-Q4"),
])
def test_period_filter_matches_frequency(name, path, start, end):
    requests = []
    with make_client(requests) as client:
        client.tablefile(name, startyear=2020, endyear="2026")
        client.tablefile(name, startyear=1900)  # 1900 = ganze Zeitreihe
    q = parse_qs(requests[0].url.query.decode())
    assert requests[0].url.path.endswith(path)
    assert (q["startPeriod"], q["endPeriod"]) == ([start], [end])
    assert requests[1].url.query == b""


def test_last_week_of_year():
    requests = []
    with make_client(requests) as client:
        client.tablefile("aktivitaetsindex_woechentlich", endyear=2025)
    assert parse_qs(requests[0].url.query.decode())["endPeriod"] == ["2025-W52"]


def test_laender_are_posted_as_list():
    requests = []
    with make_client(requests) as client:
        result = client.tablefile("bankstatistik_laender")
    assert result.is_gzip and gzip.decompress(result.content).decode() == LAND
    ids = json.loads(requests[0].content)
    assert requests[0].method == "POST" and len(ids) == len(set(ids)) == 12 * 16 and "BBBK7.Q.OEAI01H" in ids


def test_errors():
    with make_client([]) as client:
        with pytest.raises(QuelleError, match="Filter timeslices"):
            client.tablefile("bankzinsen_monatlich", timeslices=2)
        with pytest.raises(QuelleError, match="unbekannter Datensatz"):
            client.tablefile("aktien")
    with make_client([], 400, '{"detail":"Period restriction"}') as client:
        with pytest.raises(QuelleError, match="Period restriction"):
            client.tablefile("bankzinsen_monatlich")
    with make_client([], 404, "{}") as client, pytest.raises(QuelleError) as exc:
        client.tablefile("bankzinsen_monatlich")
    assert exc.value.code == 104
    with make_client([], 413, "{}") as client, pytest.raises(InVorbereitung):
        client.tablefile("bankstatistik_laender")
    with make_client([], body="<html>Wartung</html>") as client, pytest.raises(QuelleError, match="keine CSV"):
        client.tablefile("bankzinsen_monatlich")


def test_parse_interest_rates():
    rows = parse(ZINSEN.encode(), "bankzinsen_monatlich").data.to_pylist()
    assert len(rows) == 3  # geheim gehaltener Wert fällt weg
    old, new, volume = rows
    assert (new["value"], new["value_unit"], new["value_flag"], new["year"]) == (4.26, "% p.a.", "P", 2026)
    assert old["value_flag"] is None and new["time_label"] == "monatlich"
    assert (new["reihe"], new["zinsart_label"], new["geschaeft_label"]) == (ZINS, "Effektivzinssatz", "Neugeschäft")
    assert volume["value_unit"] == "Mio. EUR" and volume["reihe_label"] == "Volumen mit Umbruch; und Semikolon"


def test_parse_other_datasets():
    (row,) = parse(IMMO.encode(), "immobilienpreise_quartal").data.to_pylist()
    assert (row["gebiet_label"], row["anbieter_label"], row["value_unit"]) == ("Deutschland", "vdpResearch", "2025=100")
    (row,) = parse(MAUT.encode(), "lkw_maut_taeglich").data.to_pylist()
    assert row["bereinigung_label"] == "kalender- und saisonbereinigt"
    assert _unit("Anzahl", "3") == "Anzahl (10^3)" and _unit("Mio EUR", "6") == "Mio. EUR"
    with pytest.raises(SilverValidationError, match="keine Bundesbank-Datei"):
        parse(b"a;b\n1;2\n", "bankzinsen_monatlich")
    with pytest.raises(SilverValidationError, match="Mehrere Häufigkeiten"):
        parse((MAUT + MAUT.splitlines()[1].replace("D;", "M;", 1)).encode(), "lkw_maut_taeglich")


def test_parse_states():
    rows = {r["region_code"]: r for r in parse(LAND.encode(), "bankstatistik_laender").data.to_pylist()}
    assert set(rows) == {"08", "09"} and len({c for c, _ in LAENDER.values()}) == 16
    by = rows["09"]
    assert (by["region_level"], by["region_label"], by["kennzahl"]) == ("DLAND", "Bayern", "OEAI01")
    assert by["value"] == 782.237 and by["value_unit"] == "Mrd. EUR"
    with pytest.raises(SilverValidationError, match="Bundesland passt nicht"):
        parse(LAND.replace("/ Bayern", "/ Hessen").encode(), "bankstatistik_laender")


def test_import_to_iceberg_end_to_end(tmp_path):
    store, state = MemoryStore(), MemoryState()
    answers = iter([413])  # erster Abruf noch in Vorbereitung, der Import fragt erneut
    waits = []

    def handler(request):
        status = next(answers, 200)
        return httpx.Response(status, text=body_for(request) if status == 200 else "{}")

    stats = Ingestor(store, state, sleep=waits.append).run(
        ["bundesbank"], date(2026, 9, 1), intervals={"bundesbank": 0},
        client_factory=lambda db: BundesbankClient(transport=httpx.MockTransport(handler)))["bundesbank"]
    assert (stats.ok, stats.failed) == (len(DATASETS), 0) and 30.0 in waits
    assert all(r["s3_key"].endswith(".bbkcsv.csv.gz") for r in state.rows)
    catalog = load_catalog({"uri": f"sqlite:///{tmp_path}/cat.db", "warehouse": f"file://{tmp_path}/wh"})
    loaded = SilverLoader(store, state, catalog).run()
    assert (loaded.ok, loaded.failed) == (len(DATASETS), 0), loaded.failures
    rows = catalog.load_table("bundesbank.bankstatistik_laender").scan().to_arrow().to_pylist()
    assert len(rows) == 2 and {r["source_database"] for r in rows} == {"bundesbank"}
