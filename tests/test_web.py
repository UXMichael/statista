"""Tests der Oberfläche. Brauchen ein erreichbares PostgreSQL (``STATISTA_TEST_DATABASE_URL``),
z.B. das aus docker-compose; ohne werden sie übersprungen. Die Tests legen ein eigenes
Schema-freies Datenbank-Objekt an und räumen danach auf.
"""

import io
import os
import uuid
import zipfile
from urllib.parse import parse_qs, unquote, unquote_plus

import httpx
import pytest

pytest.importorskip("fastapi")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient  # noqa: E402

from statista import GenesisClient  # noqa: E402
from statista.state import FetchLog  # noqa: E402
from statista.storage import RawStore, S3Settings  # noqa: E402
from statista.web.app import create_app  # noqa: E402
from statista.web.worker import Scheduler, Task, Worker, task_from_schedule  # noqa: E402

BASE_DSN = os.environ.get("STATISTA_TEST_DATABASE_URL")


def test_task_description_and_schedule_mapping():
    t = task_from_schedule({"name": "Nacht", "mode": "tables", "databases": ["destatis"],
                            "tables": ["61111-0001"], "params": {"endyear": "2020"}, "months": None})
    assert t.kind == "tables" and t.tables == {"destatis": ["61111-0001"]} and t.params == {"endyear": "2020"}
    assert "1 Tabelle(n)" in t.describe() and t.trigger == "Zeitplan „Nacht“"
    m = task_from_schedule({"name": "x", "mode": "modified", "databases": ["destatis"], "months": 2,
                            "selection": "12*", "params": {}})
    assert m.describe() == "Aktualisieren letzte 2 Monate: Destatis (GENESIS-Online), Auswahl 12*"
    # Quellen mit festen Datensätzen kennen keinen Zeitraum
    assert Task("modified", ["oilbulletin", "ezb"], months=3).describe() == \
        "Aktualisieren: EU Weekly Oil Bulletin, EZB Wechselkurse"


def test_cron_validation():
    Scheduler.validate("0 3 * * 1")
    with pytest.raises(ValueError):
        Scheduler.validate("jeden Montag")


@pytest.fixture()
def dsn():
    if not BASE_DSN:
        pytest.skip("STATISTA_TEST_DATABASE_URL nicht gesetzt")
    name = f"statista_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(BASE_DSN, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    url = BASE_DSN.rsplit("/", 1)[0] + "/" + name
    yield url
    with psycopg.connect(BASE_DSN, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


class FakeS3:
    def __init__(self):
        self.objects = {}

    def head_bucket(self, Bucket):
        pass

    def put_object(self, Bucket, Key, Body, ContentType="application/octet-stream", **kw):
        self.objects[Key] = (Body, ContentType)

    def get_object(self, Bucket, Key):
        body, ctype = self.objects[Key]
        return {"Body": io.BytesIO(body), "ContentType": ctype}


def zipped(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("t.csv", text)
    return buf.getvalue()


def handler(request: httpx.Request):
    path = request.url.path.split("/rest/2020/")[1]
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    status = {"Code": 0, "Content": "ok", "Type": "Information"}
    if path == "catalogue/tables":
        if form["selection"] == "61*":
            return httpx.Response(200, json={"Status": status, "List": [
                {"Code": "61111-0001", "Content": "Verbraucherpreisindex: Deutschland, Jahre", "Time": "1991-2025"}]})
        return httpx.Response(200, json={"Status": {"Code": 104, "Content": "keine", "Type": "Information"}})
    if path == "data/tablefile":
        return httpx.Response(200, content=zipped(f"jahr;wert\n{form.get('endyear', 'alle')};1\n"),
                              headers={"content-type": "application/zip"})
    raise AssertionError(path)


def test_ui_fetch_catalog_and_schedule(dsn):
    s3 = FakeS3()
    state_factory = lambda: FetchLog(dsn)  # noqa: E731
    store_factory = lambda: RawStore(S3Settings(bucket="raw"), client=s3)  # noqa: E731
    client_factory = lambda db: GenesisClient.destatis(token="T" * 32, transport=httpx.MockTransport(handler))  # noqa: E731
    worker = Worker(store_factory, state_factory, client_factory, intervals={"destatis": 0})
    with state_factory() as st:
        st.migrate()
    app = create_app(worker=worker, state_factory=state_factory, store_factory=store_factory,
                     client_factory=client_factory, start_background=False)
    web = TestClient(app)

    # Katalog laden (synchron über den Worker) und durchsuchen
    worker.run_task(Task("catalog", ["destatis"]))
    page = web.get("/tabellen", params={"q": "Verbraucherpreis", "db": "destatis"})
    assert page.status_code == 200 and "61111-0001" in page.text

    # Gezielter Abruf mit Filter
    r = web.post("/abruf", data={"db": "destatis", "codes": "61111-0001", "endyear": "2020"},
                 follow_redirects=False)
    assert r.status_code == 303 and len(worker.pending) == 1
    task = worker.pending.pop()
    assert task.params == {"endyear": "2020"}
    worker.run_task(task)
    key = next(k for k in s3.objects if k.endswith(".zip"))
    assert key.startswith("destatis/61111/61111-0001/abruf=") and ".ffcsv.zip" in key
    assert key.split("/")[-1] != "61111-0001.ffcsv.zip"  # gefilterter Abruf als eigene Variante

    data = web.get("/daten")
    assert "61111-0001" in data.text
    with state_factory() as st:
        fetch_id = st.fetches(status="ok")[0]["id"]
    dl = web.get(f"/daten/{fetch_id}/download")
    assert dl.status_code == 200 and dl.content == s3.objects[key][0]

    # Zeitplan anlegen, ungültigen ablehnen
    bad = web.post("/jobs", data={"name": "x", "mode": "modified", "databases": "destatis",
                                  "cron_custom": "irgendwann"}, follow_redirects=False)
    assert "Ung%C3%BCltiger" in bad.headers["location"] or "Ungültiger" in bad.headers["location"]
    ok = web.post("/jobs", data={"name": "Wöchentlich", "mode": "tables", "databases": "destatis",
                                 "cron": "0 3 * * 1", "tables": "61111-0001\n61111-0002"},
                  follow_redirects=False)
    assert ok.status_code == 303
    with state_factory() as st:
        (sched,) = st.schedules()
    assert sched["name"] == "Wöchentlich" and sched["tables"] == ["61111-0001", "61111-0002"]
    assert web.get("/jobs").status_code == 200
    web.post(f"/jobs/{sched['id']}/ausfuehren", follow_redirects=False)
    assert worker.pending[-1].tables == {"destatis": ["61111-0001", "61111-0002"]}

    runs = web.get("/laeufe")
    assert runs.status_code == 200
    assert web.get("/").status_code == 200


def test_ui_eurostat(dsn):
    from test_eurostat import make_client

    s3 = FakeS3()
    factories = dict(state_factory=lambda: FetchLog(dsn), client_factory=lambda db: make_client(),
                     store_factory=lambda: RawStore(S3Settings(bucket="raw"), client=s3))
    worker = Worker(intervals={"eurostat": 0}, **factories)
    web = TestClient(create_app(worker=worker, start_background=False, **factories))
    worker.run_task(Task("catalog", ["eurostat"]))
    for q in ("demo_pj", "Bevölkerung"):
        page = web.get("/tabellen", params={"q": q, "db": "eurostat"})
        assert "demo_pjan" in page.text and "744.005" in page.text and "Regionalschlüssel" not in page.text
    detail = web.get("/tabellen/eurostat/PRC_HICP_MINR")
    assert detail.status_code == 200 and "fester Ausschnitt" in detail.text
    assert web.get("/tabellen/eurostat/gibtsnicht").status_code == 200
    assert web.get("/merkmale/eurostat/geo").status_code == 404

    web.post("/abruf", data={"db": "eurostat", "codes": "NAMA_10_PC", "startyear": "1900"}, follow_redirects=False)
    worker.run_task(worker.pending.pop())
    with FetchLog(dsn) as st:
        (row,) = st.fetches(status="ok")
        assert (row["table_code"], row["format"], row["variant"]) == ("nama_10_pc", "sdmxcsv", None)
        assert [f["id"] for f in st.silver_pending()] == [row["id"]]
    assert "nama_10_pc.sdmxcsv.csv.gz" in web.get("/tabellen/eurostat/nama_10_pc").text
    home = web.get("/").text
    assert 'value="eurostat" checked' in home and 'value="ezb" checked' in home and "Zeitraum für GENESIS" in home
    # Ohne Auswahl wird nichts eingereiht
    empty = web.post("/import", data={"months": "1"}, follow_redirects=False)
    assert "Keine" in unquote(empty.headers["location"]) and not worker.pending
    web.post("/import", data={"months": "1", "databases": ["eurostat", "ezb"]}, follow_redirects=False)
    assert worker.pending.pop().databases == ["eurostat", "ezb"]


def test_silver_pending_covers_every_source(dsn):
    from statista.sources import SOURCES

    with FetchLog(dsn) as st:
        st.migrate()
        run = st.start_run(["destatis"], None)
        expected = set()
        for name, source in SOURCES.items():
            fetch = st.begin(run, name, "x", "x", None, source.fmt or "ffcsv")
            st.finish(fetch, "ok", bucket="raw", key=f"{name}/x", size=1, sha256="0")
            expected.add(name)
        fetch = st.begin(run, "destatis", "y", "y", None, "xlsx")  # GENESIS-Excel lässt sich nicht umwandeln
        st.finish(fetch, "ok", bucket="raw", key="destatis/y", size=1, sha256="0")
        pending = st.silver_pending()
        assert {f["database"] for f in pending} == expected and fetch not in {f["id"] for f in pending}
        assert [f["database"] for f in st.silver_pending(database="bundesbank")] == ["bundesbank"]


def test_migration_marks_old_filtered_fetches(dsn):
    with FetchLog(dsn) as st:
        st.migrate()
        run = st.start_run(["destatis"], None)
        with st.conn.cursor() as cur:
            # Stand vor der Spalte, samt der Sicht darauf
            cur.execute("DROP VIEW ingest.latest_fetch; ALTER TABLE ingest.fetch_log DROP COLUMN variant; "
                        "CREATE VIEW ingest.latest_fetch AS SELECT DISTINCT ON (database, table_code) * "
                        "FROM ingest.fetch_log WHERE status = 'ok' ORDER BY database, table_code, finished_at DESC")
            for table, name in (("1-1", "1-1.ab12cd34.ffcsv.zip"), ("1-2", "1-2.ffcsv.zip")):
                cur.execute("INSERT INTO ingest.fetch_log (run_id, database, table_code, format, status, s3_key, "
                            "finished_at) VALUES (%s, 'destatis', %s, 'ffcsv', 'ok', %s, now())",
                            (run, table, f"destatis/1/{table}/abruf=2026-12-01/{name}"))
        st.migrate()
        st.migrate()  # wiederholbar
        assert st.last_ok("destatis", "1-1") is None and st.last_ok("destatis", "1-1", "ab12cd34")
        assert st.last_ok("destatis", "1-2") is not None


def test_worker_counts_warehouse_and_maintains_once_a_day(monkeypatch):
    import statista.silver as silver

    class State:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def stored_bytes(self):
            return 15_000_000_000

    class Store:
        def bucket_bytes(self, bucket):
            return 6_000_000_000

    monkeypatch.setenv("STATISTA_SILVER_AUTO", "1")
    monkeypatch.setenv("STATISTA_MAX_STORAGE_GB", "20")
    w = Worker(store_factory=Store, state_factory=State)
    assert w.stored_gb() == 21 and w._should_stop()

    runs = []
    monkeypatch.setattr(silver, "maintain_from_env", lambda: runs.append(1) or [])
    w._maintain()
    w._maintain()
    assert runs == [1]
    monkeypatch.setenv("STATISTA_MAINTAIN_DAYS", "0")
    Worker(store_factory=Store, state_factory=State)._maintain()
    assert runs == [1]


def test_structure_variables_lists_all_merkmale_with_position():
    from statista.web.app import _structure_variables

    meta = {"Structure": {
        "Head": {"Code": "61111", "Type": "Statistik", "Structure": [
            {"Code": "DINSG", "Content": "Deutschland", "Type": "Merkmal", "Values": "1",
             "Structure": [{"Code": "PREIS1", "Content": "VPI", "Type": "Merkmal", "Values": "-1"}]}]},
        "Columns": [{"Code": "JAHR", "Content": "Jahr", "Type": "Merkmal",
                     "Structure": [{"Code": "MONAT", "Content": "Monate", "Type": "Merkmal"}]}],
        "Rows": [{"Code": "CC13A5", "Content": "COICOP", "Type": "Merkmal", "Values": "275"}]}}
    got = [(v["code"], v["position"]) for v in _structure_variables(meta)]
    assert got == [("DINSG", "Kopf"), ("PREIS1", "Kopf"), ("JAHR", "Spalte"), ("MONAT", "Spalte"),
                   ("CC13A5", "Zeile")]


def test_worker_stops_at_storage_limit(monkeypatch):
    class State:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def stored_bytes(self):
            return 21_000_000_000

    monkeypatch.setenv("STATISTA_MAX_STORAGE_GB", "20")
    w = Worker(state_factory=State)
    assert w._should_stop() and "Obergrenze 20 GB" in w.last_error
    monkeypatch.setenv("STATISTA_MAX_STORAGE_GB", "50")
    assert not Worker(state_factory=State)._should_stop()


def test_ui_energie(dsn):
    from test_energie import eia_client, wob_client

    pytest.importorskip("openpyxl")
    s3 = FakeS3()
    clients = {"oilbulletin": wob_client, "eia": lambda: eia_client([])}
    factories = dict(state_factory=lambda: FetchLog(dsn), client_factory=lambda db: clients[db](),
                     store_factory=lambda: RawStore(S3Settings(bucket="raw"), client=s3))
    worker = Worker(intervals={"oilbulletin": 0, "eia": 0}, **factories)
    web = TestClient(create_app(worker=worker, start_background=False, **factories))
    worker.run_task(Task("catalog", ["oilbulletin", "eia"]))
    wob = web.get("/tabellen/oilbulletin/wob_preise")
    assert wob.status_code == 200 and "Weekly Oil Bulletin" in wob.text and "Filter gibt es nicht" in wob.text
    assert "Eurostat-Datenbrowser" not in wob.text and 'name="startyear"' not in wob.text
    eia = web.get("/tabellen/eia/rohoel_spot")
    assert eia.status_code == 200 and 'name="startyear"' in eia.text and 'name="timeslices"' not in eia.text
    web.post("/abruf", data={"db": "oilbulletin", "codes": "wob_preise"}, follow_redirects=False)
    worker.run_task(worker.pending.pop())
    with FetchLog(dsn) as st:
        (row,) = st.fetches(status="ok")
        assert (row["table_code"], row["format"]) == ("wob_preise", "xlsx")


def test_ui_sources_page(dsn):
    from test_energie import wob_client
    from test_ezb import make_client as ezb_client

    s3 = FakeS3()
    clients = {"oilbulletin": wob_client, "ezb": lambda: ezb_client([])}
    factories = dict(state_factory=lambda: FetchLog(dsn), client_factory=lambda db: clients[db](),
                     store_factory=lambda: RawStore(S3Settings(bucket="raw"), client=s3))
    worker = Worker(intervals={"oilbulletin": 0, "ezb": 0}, **factories)
    web = TestClient(create_app(worker=worker, start_background=False, **factories))
    with FetchLog(dsn) as st:
        st.migrate()  # macht sonst der Start der Oberfläche
    page = web.get("/quellen")
    assert page.status_code == 200 and "EZB Wechselkurse" in page.text and "Energiepreise" in page.text
    assert "noch nicht bekannt" in page.text  # Katalog leer

    worker.run_task(Task("catalog", ["oilbulletin", "ezb"]))
    page = web.get("/quellen").text
    assert "eurokurse_taeglich" in page and "wob_preise" in page and "keine Filter" in page

    def submit(db, data):
        r = web.post(f"/quellen/{db}/import", data=data, follow_redirects=False)
        assert r.status_code == 303
        return worker.pending.pop() if worker.pending else unquote_plus(r.headers["location"])

    # Datensätze auswählen: nur Filter, die die Quelle kennt
    t = submit("ezb", {"action": "auswahl", "codes": "eurokurse_taeglich", "startyear": "2020",
                       "regionalkey": "05*"})
    assert (t.kind, t.tables, t.params) == ("tables", {"ezb": ["eurokurse_taeglich"]}, {"startyear": "2020"})
    assert "Keinen Datensatz" in submit("ezb", {"action": "auswahl"})
    t = submit("oilbulletin", {"action": "alle", "selection": "egal"})
    assert (t.kind, t.databases, t.selection) == ("modified", ["oilbulletin"], "")
    # Eurostat: Themen und weitere Codes werden zur Auswahl
    t = submit("eurostat", {"themes": ["energie", "bip"], "selection": "demo_gind", "months": "6"})
    assert (t.selection, t.months) == ("energie,bip,demo_gind", 6)
    t = submit("destatis", {"selection": "12411*", "months": "2", "force": "true"})
    assert (t.selection, t.months, t.force) == ("12411*", 2, True)

    # Treffer aus mehreren Quellen gemeinsam abrufen, ohne Filter
    web.post("/abruf", data={"codes": ["ezb|eurokurse_monatlich", "oilbulletin|wob_preise"], "endyear": "2020"},
             follow_redirects=False)
    t = worker.pending.pop()
    assert t.tables == {"ezb": ["eurokurse_monatlich"], "oilbulletin": ["wob_preise"]} and t.params == {}
    search = web.get("/tabellen", params={"q": "wob", "db": ""}).text
    assert 'value="oilbulletin|wob_preise"' not in search or "mehreren Quellen" in search
    detail = web.get("/tabellen/ezb/eurokurse_taeglich").text
    assert 'name="startyear"' in detail and 'name="timeslices"' not in detail and "EZB-Statistiken" in detail


def test_ui_live_page_and_api():
    from test_smard import make_client, ms

    from statista.live import LiveData

    live = LiveData(smard_factory=lambda: make_client([]), clock=lambda: ms(2026, 12, 21, 10) / 1000)
    web = TestClient(create_app(start_background=False, live=live))
    page = web.get("/live")
    assert page.status_code == 200 and "Day-Ahead-Strompreis" in page.text and 'href="/live"' in page.text
    data = web.get("/api/live/strompreis", params={"zone": "FR"}).json()
    assert data["ok"] and data["daten"]["zone"] == "FR" and data["daten"]["bezeichnung"] == "Frankreich"
    assert web.get("/api/live/gibtsnicht").status_code == 404
    css = web.get("/static/glut.css")
    assert css.status_code == 200 and "--brand:" in css.text
    assert web.get("/static/fonts/public-sans.woff2").status_code == 200
    assert 'href="/static/glut.css"' in page.text and "aria-current=page" in page.text
