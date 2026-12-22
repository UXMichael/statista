import io
import os
import time
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("pyiceberg")
pytest.importorskip("sqlalchemy")

from statista.silver import (  # noqa: E402
    SilverLoader,
    SilverValidationError,
    load_catalog,
    maintain,
    parse_flatfile,
    parse_value,
    read_flatfile,
    remove_orphan_files,
)

HEADER = ("statistics_code;statistics_label;time_code;time_label;time;"
          "1_variable_code;1_variable_label;1_variable_attribute_code;1_variable_attribute_label;"
          "2_variable_code;2_variable_label;2_variable_attribute_code;2_variable_attribute_label;"
          "value;value_unit;value_variable_code;value_variable_label")


def flat(*rows: str, header: str = HEADER) -> str:
    return "\ufeff" + "\n".join([header, *rows]) + "\n"


BEV = flat(
    "12411;Bevölkerungsstand;STAG;Stichtag;2023-12-31;KREISE;Kreise;09564;Nürnberg;GES;Geschlecht;GESW;weiblich;268087;Anzahl;BEVSTD;Bevölkerung",
    "12411;Bevölkerungsstand;STAG;Stichtag;2023-12-31;KREISE;Kreise;09564;Nürnberg;GES;Geschlecht;;Insgesamt;526606;Anzahl;BEVSTD;Bevölkerung",
    "12411;Bevölkerungsstand;STAG;Stichtag;2022-12-31;KREISE;Kreise;09175;Ebersberg;GES;Geschlecht;;Insgesamt;.;Anzahl;BEVSTD;Bevölkerung",
)


def zipped(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("t_flat.csv", text.encode("utf-8"))
    return buf.getvalue()


def test_parse_value():
    assert parse_value("1234,5") == (1234.5, None)
    assert parse_value("-0,1") == (-0.1, None)
    assert parse_value("-") == (None, "-")
    assert parse_value(".") == (None, ".")
    assert parse_value("(12,0)") == (12.0, "()")
    assert parse_value("abc") == (None, "?")


def test_parse_flatfile_columns():
    p = parse_flatfile(read_flatfile(zipped(BEV)), "12411-01-01-4")
    assert p.statistic == "12411" and p.rows == 3 and p.dimensions == ["ges"]
    c = p.columns
    assert c["region_level"] == ["KREISE"] * 3
    assert c["region_code"][:2] == ["09564", "09564"]
    assert c["ges"] == ["GESW", None, None]
    assert c["ges_label"][1] == "Insgesamt"
    assert c["value"] == [268087.0, 526606.0, None]
    assert c["value_flag"] == [None, None, "."]
    assert c["year"] == [2023, 2023, 2022]
    assert c["row_key"][0] == "2023-12-31|KREISE=09564|GES=GESW|BEVSTD|Anzahl"


def test_parse_flatfile_rejects_bad_files():
    with pytest.raises(SilverValidationError, match="Spalten fehlen"):
        parse_flatfile("a;b\n1;2\n", "x")
    with pytest.raises(SilverValidationError, match="keine Datenzeilen"):
        parse_flatfile(flat(), "x")
    with pytest.raises(SilverValidationError, match="Felder"):
        parse_flatfile(flat("12411;x;STAG;S;2023;KREISE"), "x")


def test_duplicate_combinations_get_sequence():
    row = "61111;VPI;JAHR;Jahr;2009;MONAT;Monate;MONAT05;Mai;DINSG;Deutschland;DG;Deutschland;{};%;PREIS1;in"
    p = parse_flatfile(flat(row.format("-"), row.format("0,1")), "61111-0002")
    assert p.columns["value_seq"] == [1, 2]
    assert p.columns["row_key"][1].endswith("#2")
    assert p.columns["region_level"] == ["DINSG", "DINSG"]
    assert "value_seq" in p.warnings[0]


class FakeStore:
    def __init__(self):
        self.objects = {}

    def get(self, key):
        return self.objects[key], "application/zip"


class FakeState:
    def __init__(self):
        self.fetches = []
        self.log = []

    def migrate(self):
        pass

    def silver_pending(self, retry_errors=False, database=None, table=None, fetch_ids=None):
        done = {e["fetch_id"] for e in self.log if e["status"] in ({"ok", "skipped"} if retry_errors
                                                                  else {"ok", "skipped", "error"})}
        return [f for f in self.fetches if f["id"] not in done]

    def silver_last_full(self, database, table):
        ts = [f["finished_at"] for f in self.fetches for e in self.log
              if e["fetch_id"] == f["id"] and e["status"] == "ok" and e["variant"] is None
              and f["table_code"] == table]
        return max(ts) if ts else None

    def silver_record(self, fetch_id, database, table, status, **kw):
        self.log.append({"fetch_id": fetch_id, "status": status, "variant": kw.get("variant"), **kw})


@pytest.fixture
def catalog(tmp_path):
    return load_catalog({"uri": f"sqlite:///{tmp_path}/cat.db", "warehouse": f"file://{tmp_path}/wh"})


def add_fetch(store, state, key, content, table="12411-01-01-4", minutes=0):
    fid = len(state.fetches) + 1
    store.objects[key] = content
    state.fetches.append({"id": fid, "database": "regionalstatistik", "statistic_code": "12411",
                          "table_code": table, "s3_key": key, "sha256": "abc", "source_updated": None,
                          "finished_at": datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(minutes=minutes)})
    return fid


def test_loader_overwrite_upsert_and_schema_evolution(catalog):
    store, state = FakeStore(), FakeState()
    base = "regionalstatistik/12411/12411-01-01-4/abruf=2026-12-01/"
    add_fetch(store, state, base + "12411-01-01-4.ffcsv.zip", zipped(BEV))
    stats = SilverLoader(store, state, catalog).run()
    assert stats.ok == 1 and stats.rows == 3
    tbl = catalog.load_table("regionalstatistik.stat_12411")
    assert tbl.scan().to_arrow().num_rows == 3

    # Erneuter Vollabruf ersetzt die Partition, keine Duplikate
    add_fetch(store, state, base + "12411-01-01-4.ffcsv.zip", zipped(BEV), minutes=5)
    SilverLoader(store, state, catalog).run()
    assert catalog.load_table("regionalstatistik.stat_12411").scan().to_arrow().num_rows == 3

    # Gefilterter Abruf (Variante) wird per Upsert eingemischt
    changed = BEV.replace(";.;Anzahl", ";143011;Anzahl")
    add_fetch(store, state, base + "12411-01-01-4.1a2b3c4d.ffcsv.zip", zipped(changed), minutes=10)
    SilverLoader(store, state, catalog).run()
    data = catalog.load_table("regionalstatistik.stat_12411").scan().to_arrow()
    assert data.num_rows == 3
    assert sorted(v for v in data["value"].to_pylist()) == [143011.0, 268087.0, 526606.0]

    # Andere Tabelle derselben Statistik mit neuem Merkmal → neue Spalte
    other = flat("12411;Bevölkerungsstand;STAG;Stichtag;2023-12-31;DLAND;Länder;09;Bayern;ALTX20;Alter;ALT000B03;unter 3;1;Anzahl;BEVSTD;Bevölkerung")
    add_fetch(store, state, "regionalstatistik/12411/12411-02-03-4/abruf=2026-12-01/12411-02-03-4.ffcsv.zip",
              zipped(other), table="12411-02-03-4", minutes=15)
    SilverLoader(store, state, catalog).run()
    tbl = catalog.load_table("regionalstatistik.stat_12411")
    assert {"altx20", "altx20_label", "ges"} <= set(tbl.schema().column_names)
    data = tbl.scan().to_arrow()
    assert data.num_rows == 4
    rows = {r["table_code"]: r for r in data.to_pylist()}
    assert rows["12411-02-03-4"]["ges"] is None and rows["12411-02-03-4"]["region_code"] == "09"

    # Nichts Neues → nichts zu tun
    assert SilverLoader(store, state, catalog).run().ok == 0
    assert maintain(catalog, older_than_days=0)


def test_loader_skips_superseded_and_records_errors(catalog):
    store, state = FakeStore(), FakeState()
    base = "regionalstatistik/12411/12411-01-01-4/"
    old = add_fetch(store, state, base + "abruf=2026-11-01/12411-01-01-4.ffcsv.zip", zipped(BEV))
    add_fetch(store, state, base + "abruf=2026-12-01/12411-01-01-4.ffcsv.zip", zipped(BEV), minutes=1)
    bad = add_fetch(store, state, "x/12411-09.ffcsv.zip", zipped("kaputt"), table="12411-09", minutes=2)
    stats = SilverLoader(store, state, catalog).run()
    assert (stats.ok, stats.skipped, stats.failed) == (1, 1, 1)
    status = {e["fetch_id"]: e["status"] for e in state.log}
    assert status[old] == "skipped" and status[bad] == "error"


def _age_files(root, days):
    stamp = time.time() - days * 86400
    for path in root.rglob("*"):
        if path.is_file():
            os.utime(path, (stamp, stamp))


def test_maintain_deletes_orphans_but_keeps_live_and_recent_files(catalog, tmp_path):
    store, state = FakeStore(), FakeState()
    key = "regionalstatistik/12411/12411-01-01-4/abruf=2026-12-01/12411-01-01-4.ffcsv.zip"
    for i in range(4):
        add_fetch(store, state, key, zipped(BEV), minutes=i)
        SilverLoader(store, state, catalog).run()
    parquet = lambda: list((tmp_path / "wh").rglob("*.parquet"))  # noqa: E731
    assert len(parquet()) == 4

    maintain(catalog, older_than_days=-1, retain_last=1)
    assert len(parquet()) == 4  # zu jung, könnte zu einem laufenden Schreibvorgang gehören
    _age_files(tmp_path / "wh", 10)
    report = maintain(catalog, older_than_days=7)
    assert len(parquet()) == 1 and any("verwaiste Dateien" in line for line in report)
    assert catalog.load_table("regionalstatistik.stat_12411").scan().to_arrow().num_rows == 3


def test_maintain_keeps_files_of_retained_snapshots(catalog, tmp_path):
    store, state = FakeStore(), FakeState()
    key = "regionalstatistik/12411/12411-01-01-4/abruf=2026-12-01/12411-01-01-4.ffcsv.zip"
    for i in range(3):
        add_fetch(store, state, key, zipped(BEV), minutes=i)
        SilverLoader(store, state, catalog).run()
    _age_files(tmp_path / "wh", 10)
    maintain(catalog, older_than_days=7)  # Snapshots sind frisch, nichts läuft ab
    tbl = catalog.load_table("regionalstatistik.stat_12411")
    for snap in tbl.metadata.snapshots:
        tbl.scan(snapshot_id=snap.snapshot_id).to_arrow()  # jede Version bleibt lesbar


def test_maintain_refuses_when_listing_and_metadata_disagree(catalog, tmp_path):
    store, state = FakeStore(), FakeState()
    add_fetch(store, state, "x/12411-01-01-4.ffcsv.zip", zipped(BEV))
    SilverLoader(store, state, catalog).run()
    _age_files(tmp_path / "wh", 10)
    data = next((tmp_path / "wh").rglob("*.parquet"))
    data.rename(tmp_path / "weg.parquet")
    before = sorted((tmp_path / "wh").rglob("*"))
    assert remove_orphan_files(catalog.load_table("regionalstatistik.stat_12411")) == (0, 0)
    assert sorted((tmp_path / "wh").rglob("*")) == before


def test_filtered_load_merges_many_rows_in_one_file(catalog, tmp_path):
    store, state = FakeStore(), FakeState()
    line = "12411;B;STAG;S;{y}-12-31;KREISE;Kreise;{k:05d};K;GES;G;GESW;w;{v};Anzahl;BEVSTD;Bev"
    rows = [(y, k) for y in range(2000, 2020) for k in range(200)]
    add_fetch(store, state, "x/12411-01-01-4.ffcsv.zip", zipped(flat(*(line.format(y=y, k=k, v=1) for y, k in rows))))
    part = [(y, k) for y, k in rows if y >= 2010] + [(2020, 1)]
    add_fetch(store, state, "x/12411-01-01-4.1a2b3c4d.ffcsv.zip",
              zipped(flat(*(line.format(y=y, k=k, v=2) for y, k in part))), minutes=1)
    assert SilverLoader(store, state, catalog).run().ok == 2
    tbl = catalog.load_table("regionalstatistik.stat_12411")
    data = tbl.scan().to_arrow()
    assert data.num_rows == len(rows) + 1 and len(set(data["row_key"].to_pylist())) == data.num_rows
    assert sum(v == 2 for v in data["value"].to_pylist()) == len(part)
    assert len(list(tbl.scan().plan_files())) == 1
