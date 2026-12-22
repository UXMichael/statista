import io
import json
import zipfile
from datetime import date, datetime, timezone
from urllib.parse import parse_qs

import httpx
import pytest

from statista import GenesisClient
from statista.ingest import Ingestor, Throttle, _variant, discover, since_from_months
from statista.storage import RawStore, S3Settings, raw_key


def status(code=0, content="erfolgreich", type_="Information", **extra):
    return {"Status": {"Code": code, "Content": content, "Type": type_}, **extra}


def zipped(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("t.csv", text)
    return buf.getvalue()


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.buckets = set()

    def head_bucket(self, Bucket):
        if Bucket not in self.buckets:
            raise RuntimeError("404")

    def create_bucket(self, Bucket):
        self.buckets.add(Bucket)

    def put_object(self, Bucket, Key, Body, **kw):
        self.objects[(Bucket, Key)] = Body


class FakeLog:
    def __init__(self):
        self.rows = {}
        self.last = {}
        self.runs = {}

    def migrate(self):
        pass

    def start_run(self, databases, since, trigger="cli"):
        self.runs["r"] = {}
        return "r"

    def update_run(self, run_id, **fields):
        self.runs[run_id].update(fields)

    def last_ok(self, database, table, variant=None):
        return self.last.get((database, table, variant) if variant else (database, table))

    def begin(self, run_id, database, statistic, table, source_updated, format, variant=None):
        fid = len(self.rows) + 1
        self.rows[fid] = {"table": table, "statistic": statistic, "variant": variant}
        return fid

    def finish(self, fetch_id, status, **kw):
        self.rows[fetch_id].update(status=status, **kw)


def genesis_handler(calls):
    def handler(request: httpx.Request):
        path = request.url.path.split("/rest/2020/")[1]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        calls.append((path, form))
        if path == "catalogue/modifieddata":
            return httpx.Response(200, json=status(List=[
                {"Code": "61111", "Type": "Aktualisierte Statistiken", "Date": "18.12.2026", "Content": "VPI"},
                None,
                {"Code": "99999-0001", "Type": "Neue Tabellen", "Date": "01.11.2026", "Content": "Neu"},
            ]))
        if path == "catalogue/tables2statistic":
            return httpx.Response(200, json=status(List=[
                {"Code": "61111-0001", "Content": "a"}, {"Code": "61111-0002", "Content": "b"},
            ]))
        if path == "data/tablefile":
            if form["name"] == "61111-0002":
                return httpx.Response(200, json=status(7000, "kein Datenquader", "Fehler"))
            return httpx.Response(200, content=zipped("x;y\n1;2\n"), headers={"content-type": "application/zip"})
        raise AssertionError(path)
    return handler


def make_client(calls):
    return GenesisClient.destatis(token="T" * 32, transport=httpx.MockTransport(genesis_handler(calls)))


def test_raw_key_layout():
    key = raw_key("regionalstatistik", "12411", "12411-01-01-4", date(2026, 12, 20), "12411-01-01-4.ffcsv.zip")
    assert key == "regionalstatistik/12411/12411-01-01-4/abruf=2026-12-20/12411-01-01-4.ffcsv.zip"


def test_since_from_months():
    assert since_from_months(3, date(2026, 12, 20)) == date(2026, 9, 20)
    assert since_from_months(3, date(2026, 2, 28)) == date(2025, 11, 28)
    assert since_from_months(1, date(2026, 3, 31)) == date(2026, 2, 28)


def test_discover_resolves_statistics_and_new_tables():
    calls = []
    with make_client(calls) as c:
        refs = discover(c, "destatis", date(2026, 9, 20), Throttle(0, sleep=lambda s: None))
    assert [r.table for r in refs] == ["61111-0001", "61111-0002", "99999-0001"]
    assert refs[0].statistic == "61111" and refs[0].source_updated == date(2026, 12, 18)
    assert calls[0][1]["date"] == "20.09.2026"


def test_ingest_stores_raw_unchanged_and_logs_status():
    calls, s3, state = [], FakeS3(), FakeLog()
    store = RawStore(S3Settings(bucket="raw"), client=s3)
    # 99999-0001 wurde nach seiner Aktualisierung schon geholt -> übersprungen
    state.last[("destatis", "99999-0001")] = datetime(2026, 11, 2, tzinfo=timezone.utc)
    results = Ingestor(store, state, sleep=lambda s: None).run(
        ["destatis"], date(2026, 9, 20), client_factory=lambda db: make_client(calls), intervals={"destatis": 0})

    st = results["destatis"]
    assert (st.planned, st.ok, st.no_data, st.skipped, st.failed) == (3, 1, 1, 1, 0)
    raw = [k for (_, k) in s3.objects if k.endswith(".zip")]
    assert len(raw) == 1 and raw[0].startswith("destatis/61111/61111-0001/abruf=")
    assert s3.objects[("raw", raw[0])] == zipped("x;y\n1;2\n")  # unverändert
    meta = json.loads(s3.objects[("raw", raw[0].rsplit("/", 1)[0] + "/_meta.json")])
    assert meta["params"]["startyear"] == 1900 and meta["source_updated"] == "2026-12-18"
    tablefile_forms = [f for p, f in calls if p == "data/tablefile"]
    assert all(f["startyear"] == "1900" for f in tablefile_forms)
    assert {r["status"] for r in state.rows.values()} == {"ok", "no_data"}
    assert state.runs["r"]["ok"] == 1


def test_throttle_retries_transport_errors():
    attempts, sleeps = [], []

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise httpx.ConnectError("reset")
        return "ok"

    assert Throttle(0, backoff=10, sleep=sleeps.append)(flaky) == "ok"
    assert sleeps == [10, 20]


def test_throttle_does_not_retry_client_errors():
    req = httpx.Request("POST", "https://x")

    def bad():
        raise httpx.HTTPStatusError("400", request=req, response=httpx.Response(400, request=req))

    with pytest.raises(httpx.HTTPStatusError):
        Throttle(0, sleep=lambda s: None)(bad)


def test_variant_marks_everything_but_the_full_time_series():
    assert _variant({"startyear": 1900}) is None and _variant({"startyear": "1900", "job": True, "result": "x"}) is None
    assert _variant({"startyear": 2020})  # nur ein Ausschnitt
    assert _variant({})  # ohne Startjahr liefert GENESIS nur die jüngsten Jahre
    assert _variant({"startyear": 1900, "regionalkey": "09*"}) != _variant({"startyear": 2020, "regionalkey": "09*"})


def test_filtered_fetch_does_not_count_as_full_fetch():
    calls, state = [], FakeLog()
    store = RawStore(S3Settings(bucket="raw"), client=FakeS3())
    filtered = Ingestor(store, state, params={"regionalkey": "09564"}, sleep=lambda s: None)
    # Nur der gefilterte Abruf ist jünger als die letzte Aktualisierung (18.12.2026)
    state.last[("destatis", "61111-0001", filtered.variant)] = datetime(2026, 12, 20, tzinfo=timezone.utc)
    run = dict(client_factory=lambda db: make_client(calls), intervals={"destatis": 0}, selection="")
    Ingestor(store, state, sleep=lambda s: None).run(["destatis"], date(2026, 9, 20), **run)
    assert "61111-0001" in {r["table"] for r in state.rows.values() if r["variant"] is None}
    # Derselbe Filter noch einmal: aktuell
    before = len([r for r in state.rows.values() if r["table"] == "61111-0001"])
    filtered.run(["destatis"], date(2026, 9, 20), **run)
    assert len([r for r in state.rows.values() if r["table"] == "61111-0001"]) == before
