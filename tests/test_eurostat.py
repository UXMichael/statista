import gzip
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

pytest.importorskip("pyiceberg")
pytest.importorskip("sqlalchemy")

from statista.errors import GenesisError  # noqa: E402
from statista.eurostat import (  # noqa: E402
    THEMES,
    EurostatClient,
    codelist_key,
    parse_codelist,
    parse_sdmx_csv,
    parse_toc,
    region_level,
)
from statista.ingest import Ingestor  # noqa: E402
from statista.silver import SilverLoader, SilverValidationError, load_catalog  # noqa: E402
from statista.storage import RawStore, S3Settings  # noqa: E402


def toc_line(title, code, kind="dataset", updated="10.12.2026", start="1960", end="2025", values="744005"):
    return "\t".join(f'"{v}"' for v in (title, code, kind, updated, "26.11.2026", start, end, values))


TOC = "\ufeff" + "\r\n".join([
    "\t".join(f'"{h}"' for h in ("title", "code", "type", "last update of data", "last table structure change",
                                "data start", "data end", "values")),
    toc_line("Datenbank nach Themen", "data", "folder", " ", " ", " ", " "),
    toc_line("        Bevölkerung am 1. Januar", "demo_pjan"),
    toc_line("        Bevölkerung am 1. Januar", "demo_pjan"),  # steht unter mehreren Themen
    toc_line("        BIP pro Kopf", "nama_10_pc", updated="09.10.2026", start="1975", values="142261"),
    toc_line("        BIP", "nama_10_gdp", updated="02.01.2026"),
    toc_line("        HVPI", "prc_hicp_minr", updated="18.11.2026", start="1996-01", end="2026-10", values="22577512"),
    toc_line("        Zu groß", "nama_10_riesig", values="6000000"),
    toc_line("        Vordefiniert", "tps00001", "table"),
]) + "\r\n"

HEAD = "DATAFLOW,LAST UPDATE,freq,unit,na_item,geo,TIME_PERIOD,OBS_VALUE,OBS_FLAG,CONF_STATUS"


def sdmx(*rows, head=HEAD):
    return "\n".join([head, *(f"ESTAT:NAMA_10_PC(1.0),09/10/26 23:00:00,{r}" for r in rows)]) + "\n"


GDP = sdmx("A,CP_EUR_HAB,B1GQ,DE,2024,51830,p,", "A,CP_EUR_HAB,B1GQ,DE2,2024,58820.5,,",
           "A,CP_EUR_HAB,B1GQ,EU27_2020,2024,39970,,", "A,CP_EUR_HAB,B1GQ,FR,2024,,c,C")
CODELISTS = {"FREQ": "A\tJährlich\n", "UNIT": "CP_EUR_HAB\tJeweilige Preise, Euro pro Kopf\n",
             "GEO": "DE\tDeutschland\nDE2\tBayern\nEU27_2020\tEuropäische Union\nFR\tFrankreich\n"}


def make_client(calls=None, data=None, **kwargs):
    calls = calls if calls is not None else []

    def handler(request: httpx.Request):
        path = request.url.raw_path.decode().split("/api/dissemination/")[1]
        calls.append(path)
        if path.startswith("catalogue/toc/txt"):
            return httpx.Response(200, content=TOC.encode())
        if "/codelist/" in path:
            code = path.split("/ESTAT/")[1].split("/")[0]
            return httpx.Response(200, content=CODELISTS[code].encode()) if code in CODELISTS else httpx.Response(404)
        if data is not None:
            return data(path)
        return httpx.Response(200, content=gzip.compress(GDP.encode()))

    return EurostatClient(transport=httpx.MockTransport(handler), sleep=lambda s: None, **kwargs)


def test_toc_lists_each_dataset_once():
    items = {i["Code"]: i for i in parse_toc(TOC)}
    assert set(items) == {"demo_pjan", "nama_10_pc", "nama_10_gdp", "prc_hicp_minr", "nama_10_riesig"}
    assert items["demo_pjan"] == {"Code": "demo_pjan", "Content": "Bevölkerung am 1. Januar", "Time": "1960–2025",
                                  "Updated": date(2026, 12, 10), "ValueCount": 744005}


def test_changed_tables_by_theme_code_and_pattern():
    since = date(2026, 9, 1)
    codes = lambda sel: {i["Code"] for i in make_client().changed_tables(since, sel)}  # noqa: E731
    # Themen und Codes unabhängig vom Stichtag, auch der große Datensatz mit festem Ausschnitt
    assert codes("") == {"demo_pjan", "nama_10_pc", "nama_10_gdp", "prc_hicp_minr"}
    assert codes("bip") == {"nama_10_pc", "nama_10_gdp"}
    assert codes("DEMO_PJAN, gibtsnicht") == {"demo_pjan"}
    # Muster nur, was seit dem Stichtag neu ist; zu Großes bleibt draußen
    assert codes("nama_10*") == {"nama_10_pc"}


def test_request_uses_key_and_year_filters():
    calls = []
    with make_client(calls) as c:
        c.tablefile("prc_hicp_minr", startyear=1900)
        c.tablefile("nama_10_pc", startyear=2020, endyear="2024")
        with pytest.raises(GenesisError, match="regionalkey"):
            c.tablefile("nama_10_pc", regionalkey="09")
        with pytest.raises(GenesisError, match="ungültig"):
            c.tablefile("../catalogue")
    assert len(calls) == 2
    assert calls[0].startswith("sdmx/2.1/data/PRC_HICP_MINR/M.I15+RCH_A.TOTAL+CP01+") and "startPeriod" not in calls[0]
    assert "+CP13+NRG+FOOD+TOT_X_NRG_FOOD.?" in calls[0]
    assert "startPeriod=2020" in calls[1] and "endPeriod=2024" in calls[1]


def _xml(status):
    return (f'<env:Envelope xmlns:env="e"><ns0:syncResponse xmlns:ns0="n"><queued><id>k-1</id>'
            f"<status>{status}</status></queued></ns0:syncResponse></env:Envelope>").encode()


@pytest.mark.parametrize("packed", [False, True])
def test_waits_for_queued_requests(packed):
    states = ["PROCESSING", "AVAILABLE"]
    pack = gzip.compress if packed else bytes

    def data(path):
        if "async/status/k-1" in path:
            return httpx.Response(200, content=_xml(states.pop(0)))
        if "async/data/k-1" in path:
            return httpx.Response(200, content=gzip.compress(GDP.encode()))
        return httpx.Response(200, content=pack(_xml("SUBMITTED")))

    assert gzip.decompress(make_client(data=data).tablefile("nama_10_pc").content).decode() == GDP


def test_errors_are_reported_and_only_server_errors_are_retryable():
    too_big = b"<S:Fault><faultcode>413</faultcode><faultstring>EXTRACTION_TOO_BIG</faultstring></S:Fault>"
    with pytest.raises(GenesisError, match="EXTRACTION_TOO_BIG") as err:
        make_client(data=lambda p: httpx.Response(413, content=too_big)).tablefile("nama_10_pc")
    assert err.value.code == 413
    with pytest.raises(httpx.HTTPStatusError):  # wiederholt der Import
        make_client(data=lambda p: httpx.Response(503)).tablefile("nama_10_pc")
    with pytest.raises(GenesisError, match="EXPIRED"):
        make_client(data=lambda p: httpx.Response(200, content=_xml("EXPIRED"))).tablefile("nama_10_pc")
    with pytest.raises(GenesisError, match="gzip"):
        make_client(data=lambda p: httpx.Response(200, content=b"\x1f\x8bkaputt")).tablefile("nama_10_pc")


@pytest.mark.parametrize("code,level", [("DE", "NUTS0"), ("EL", "NUTS0"), ("EE", "NUTS0"), ("DE2", "NUTS1"),
                                        ("DE25", "NUTS2"), ("DE254", "NUTS3"), ("EU27_2020", "AGGREGAT"),
                                        ("EA20", "AGGREGAT"), ("EA", "AGGREGAT"), ("EFTA", "AGGREGAT"),
                                        ("DE_TOT", "SONSTIGE"), ("DE001C", "SONSTIGE")])
def test_region_level(code, level):
    assert region_level(code)[0] == level


def test_parse_sdmx_csv_columns():
    labels = {k.lower(): parse_codelist(v.encode()) for k, v in CODELISTS.items()}
    p = parse_sdmx_csv(gzip.compress(GDP.encode()), "nama_10_pc", title="BIP pro Kopf",
                       labels=lambda d: labels.get(d, {}))
    rows = p.data.to_pylist()
    assert rows[0] | {"value": 51830.0, "value_raw": "51830", "value_flag": "p", "year": 2024, "time": "2024",
                      "time_code": "A", "time_label": "Jährlich", "region_level": "NUTS0", "region_code": "DE",
                      "region_label": "Deutschland", "unit": "CP_EUR_HAB", "na_item": "B1GQ", "na_item_label": None,
                      "value_unit": "Jeweilige Preise, Euro pro Kopf", "conf_status": None,
                      "row_key": "2024|freq=A|unit=CP_EUR_HAB|na_item=B1GQ|geo=DE"} == rows[0]
    assert rows[3]["value"] is None and rows[3]["value_flag"] == "c" and rows[3]["conf_status"] == "C"
    assert p.warnings == ["ohne Bezeichnungen: na_item"]


def test_parse_sdmx_csv_periods_and_odd_values():
    p = parse_sdmx_csv(sdmx("M,I15,X,DE,2026-10,1.5e2,,", "M,I15,X,DE,2026-Q1,-0.1,,", "M,I15,X,DE,2026-W05,:,,",
                            "M,I15,X,DE,2025,abc,,").encode(), "x")
    assert p.data["year"].to_pylist() == [2026, 2026, 2026, 2025]
    assert p.data["value"].to_pylist() == [150.0, -0.1, None, None]
    assert p.data["value_raw"].to_pylist()[3] == "abc" and "1 Werte sind keine Zahl" in p.warnings[0]


def test_parse_sdmx_csv_rejects_bad_files():
    for content, match in ((b"a,b\n1,2\n", "fehlen"), (HEAD.encode() + b"\n", "keine Datenzeilen"),
                           (sdmx("A,U,N,DE,2024,1,,", "A,U,N,DE,2024,2,,").encode(), "gleicher Merkmalskombination"),
                           (sdmx("A,U,N,DE").encode(), "nicht lesbar")):
        with pytest.raises(SilverValidationError, match=match):
            parse_sdmx_csv(content, "x")


class MemoryStore(RawStore):
    def __init__(self):
        self.objects = {}
        super().__init__(S3Settings(bucket="raw"), client=self)

    def head_bucket(self, Bucket):
        pass

    def put_object(self, Bucket, Key, Body, ContentType="", **kw):
        self.objects[Key] = Body

    def get(self, key):
        return self.objects[key], ""


class MemoryState:
    """Abrufstatus im Speicher, so weit Import und Silver ihn brauchen."""

    def __init__(self):
        self.rows, self.silver = [], []

    def migrate(self):
        pass

    def start_run(self, databases, since, trigger="cli"):
        return "r"

    def update_run(self, run_id, **fields):
        pass

    def last_ok(self, database, table, variant=None):
        return max((r["finished_at"] for r in self.rows if r["status"] == "ok" and r["table_code"] == table
                    and r["variant"] == variant), default=None)

    def begin(self, run_id, database, statistic, table, source_updated, format, variant=None):
        self.rows.append({"id": len(self.rows) + 1, "database": database, "statistic_code": statistic,
                          "table_code": table, "source_updated": source_updated, "format": format,
                          "variant": variant, "status": "running"})
        return len(self.rows)

    def finish(self, fetch_id, status, key=None, sha256=None, error=None, **kw):
        self.rows[fetch_id - 1].update(status=status, s3_key=key, sha256=sha256, error=error, finished_at=(
            datetime(2026, 12, 22, tzinfo=timezone.utc) + timedelta(minutes=fetch_id)))

    def silver_pending(self, **kw):
        done = {s[0] for s in self.silver}
        return [r for r in self.rows if r["status"] == "ok" and r["id"] not in done]

    def silver_last_full(self, database, table):
        return None

    def silver_record(self, fetch_id, database, table, status, **kw):
        self.silver.append((fetch_id, status, kw))


def test_import_to_iceberg_end_to_end(tmp_path):
    store, state, calls = MemoryStore(), MemoryState(), []
    run = dict(client_factory=lambda db: make_client(calls), intervals={"eurostat": 0}, selection="nama_10_pc")
    stats = Ingestor(store, state, sleep=lambda s: None).run(["eurostat"], date(2026, 9, 20), **run)["eurostat"]
    assert (stats.ok, stats.failed) == (1, 0)
    key = state.rows[0]["s3_key"]
    assert key.startswith("eurostat/nama_10_pc/nama_10_pc/abruf=") and key.endswith("/nama_10_pc.sdmxcsv.csv.gz")
    assert gzip.decompress(store.objects[key]).decode() == GDP  # unverändert
    meta = json.loads(store.objects[key.rsplit("/", 1)[0] + "/_meta.json"])
    assert meta["source"].endswith("/sdmx/2.1/data/NAMA_10_PC") and meta["label"] == "BIP pro Kopf"
    assert codelist_key("geo") in store.objects and codelist_key("na_item") not in store.objects  # 404

    # Zweiter Lauf: Stand unverändert, nichts zu holen
    again = Ingestor(store, state, sleep=lambda s: None).run(["eurostat"], date(2026, 9, 20), **run)["eurostat"]
    assert (again.ok, again.skipped) == (0, 1)

    catalog = load_catalog({"uri": f"sqlite:///{tmp_path}/cat.db", "warehouse": f"file://{tmp_path}/wh"})
    # Danach ein gefilterter Abruf in Großschreibung: ersetzt nur seine Zeilen
    changed = sdmx("A,CP_EUR_HAB,B1GQ,DE,2024,52000,,", "A,CP_EUR_HAB,B1GQ,DE,2025,53000,p,")
    client = lambda db: make_client(data=lambda p: httpx.Response(200, content=changed.encode()))  # noqa: E731
    Ingestor(store, state, params={"startyear": 2024}, sleep=lambda s: None).run(
        ["eurostat"], tables={"eurostat": ["NAMA_10_PC"]}, client_factory=client, intervals={"eurostat": 0})
    assert state.rows[-1]["variant"] and state.rows[-1]["s3_key"].endswith(".sdmxcsv.csv")
    loaded = SilverLoader(store, state, catalog).run()
    assert (loaded.ok, loaded.failed) == (2, 0), loaded.failures
    rows = {(r["region_code"], r["year"]): r for r in
            catalog.load_table("eurostat.nama_10_pc").scan().to_arrow().to_pylist()}
    assert len(rows) == 5 and rows["DE", 2024]["value"] == 52000 and rows["DE2", 2024]["region_label"] == "Bayern"
    assert rows["DE2", 2024]["statistic_label"] == "BIP pro Kopf" and rows["DE2", 2024]["source_database"] == "eurostat"


def test_themes_are_plain_codes():
    codes = [c for _, cs in THEMES.values() for c in cs]
    assert len(codes) == len(set(codes)) and all(c == c.lower() for c in codes)
