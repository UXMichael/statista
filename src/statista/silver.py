"""Silver-Schicht: Rohdateien (Bronze, Bucket ``raw``) → bereinigte Iceberg-Tabellen.

Je Statistik eine Iceberg-Tabelle ``<datenbank>.stat_<statistik>`` (z.B.
``regionalstatistik.stat_12411``) im Long-Format, partitioniert nach ``table_code``.
Eine Zeile ist ein Wert:

==========================  ==========================================================
``table_code``              GENESIS-Tabelle, aus der die Zeile stammt
``time_code``/``time``      Zeitmerkmal (``JAHR``, ``STAG`` …) und Zeitpunkt wie geliefert
``year``                    Jahr als Zahl (aus ``time``), für einfache Filter
``region_level``            Regionalmerkmal (``DINSG``, ``DLAND``, ``KREISE``, ``GEMEINDE`` …)
``region_code/_label``      Amtlicher Schlüssel und Name der Region
``<merkmal>``/``_label``    je weiteres Merkmal eine Spalte mit dem Ausprägungscode
                            (``ges`` = ``GESW``), ``NULL`` heißt "Insgesamt"
``value_variable_code``     Wertmerkmal (``BEVSTD`` …) mit Label und Einheit
``value``                   Zahl (``NULL`` bei Sonderzeichen)
``value_raw``/``value_flag`` Originaltext und Sonderzeichen (``-`` ``.`` ``x`` ``...`` ``/`` ``()``)
``value_seq``               1, bei mehrfach gelieferter gleicher Merkmalskombination 2, 3 …
``row_key``                 fachlicher Schlüssel aus allen Merkmalen, je Tabelle eindeutig
``source_*``/``loaded_at``  Herkunft: Rohdatei, Prüfsumme, Abrufzeit, Ladezeit
==========================  ==========================================================

Schreiben ist wiederholbar: Ein vollständiger Tabellenabruf ersetzt die Partition
seiner Tabelle in einem Snapshot (Delete + Insert); gefilterte Abrufe (nur ein
Bundesland …) werden per Upsert auf ``(table_code, row_key)`` eingemischt. Neue
Merkmale kommen über Iceberg-Schema-Evolution als neue Spalten dazu.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import warnings
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import bundesbank, energie, eurostat, ezb, smard

log = logging.getLogger("statista.silver")

#: Regionalmerkmale in GENESIS und der Regionalstatistik (Ebene → Spalten ``region_*``).
REGION_VARIABLES = {"DINSG", "DLAND", "REGBEZ", "KREISE", "GEMEINDE", "GEMVB", "GEMVBN", "VERBGEM", "AMTGEM"}
#: Sonderzeichen der amtlichen Statistik im Wertfeld.
SPECIAL_VALUES = {"-", ".", "x", "...", "…", "/", "X", "–"}
BASE_COLUMNS = ["statistics_code", "statistics_label", "time_code", "time_label", "time",
                "value", "value_unit", "value_variable_code", "value_variable_label"]
FIXED_NAMES = {
    "table_code", "statistic_code", "statistic_label", "time_code", "time_label", "time", "year",
    "region_level", "region_level_label", "region_code", "region_label",
    "value_variable_code", "value_variable_label", "value_unit", "value", "value_raw", "value_flag",
    "value_seq", "row_key", "source_database", "source_object_key", "source_sha256", "source_fetch_id",
    "retrieved_at", "source_updated", "loaded_at",
}
_VAR_HEADER = re.compile(r"^(\d+)_variable_(code|label|attribute_code|attribute_label)$")
_IDENT = re.compile(r"[^a-z0-9_]+")


class SilverValidationError(ValueError):
    """Rohdatei passt nicht zur erwarteten Flatfile-Struktur."""


@dataclass
class ParsedTable:
    """Ergebnis der Umwandlung einer Rohdatei, noch ohne Herkunftsspalten."""

    statistic: str
    statistic_label: str
    columns: dict[str, list[Any]]
    dimensions: list[str]
    warnings: list[str] = field(default_factory=list)

    @property
    def rows(self) -> int:
        return len(self.columns["row_key"])


def column_name(variable_code: str) -> str:
    name = _IDENT.sub("_", variable_code.lower()).strip("_") or "merkmal"
    if name[0].isdigit() or name in FIXED_NAMES or name.endswith("_label"):
        name = f"m_{name}"
    return name


def iceberg_table_name(database: str, statistic: str) -> tuple[str, str]:
    named = {eurostat.DATABASE, ezb.DATABASE, smard.DATABASE, bundesbank.DATABASE}
    if database in named or database in energie.SOURCES:  # Codes sind sprechende Namen (nama_10_gdp)
        return database, _IDENT.sub("_", statistic.lower())
    return _IDENT.sub("_", database.lower()), f"stat_{_IDENT.sub('_', statistic.lower())}"


def read_flatfile(content: bytes) -> str:
    """ZIP oder reine CSV, UTF-8 mit BOM (Flatfile-Standard), sonst Latin-1."""
    if content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".csv")] or zf.namelist()
            if len(names) != 1:
                raise SilverValidationError(f"ZIP enthält {len(names)} Dateien, erwartet 1")
            content = zf.read(names[0])
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("latin-1")


def parse_value(raw: str) -> tuple[float | None, str | None]:
    text = raw.strip()
    if text == "":
        return None, None
    if text in SPECIAL_VALUES:
        return None, text
    flag = None
    if text.startswith("(") and text.endswith(")"):  # Aussagewert eingeschränkt
        text, flag = text[1:-1].strip(), "()"
    try:
        return float(text.replace(",", ".")), flag
    except ValueError:
        return None, "?"


def parse_year(time: str) -> int | None:
    m = re.match(r"^(\d{4})", time)
    return int(m.group(1)) if m else None


def parse_flatfile(text: str, table_code: str) -> ParsedTable:
    """Flatfile-CSV (``ffcsv``) prüfen und in Silver-Spalten umwandeln."""
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")), delimiter=";")
    try:
        header = next(reader)
    except StopIteration:
        raise SilverValidationError("Datei ist leer") from None
    pos = {h: i for i, h in enumerate(header)}
    missing = [c for c in BASE_COLUMNS if c not in pos]
    if missing:
        raise SilverValidationError(f"Spalten fehlen: {', '.join(missing)} – kein GENESIS-Flatfile?")
    var_idx: dict[int, dict[str, int]] = {}
    for h, i in pos.items():
        m = _VAR_HEADER.match(h)
        if m:
            var_idx.setdefault(int(m.group(1)), {})[m.group(2)] = i
    for n, parts in var_idx.items():
        if len(parts) != 4:
            raise SilverValidationError(f"Merkmal {n}: unvollständige Spalten {sorted(parts)}")
    order = sorted(var_idx)

    cols: dict[str, list[Any]] = {k: [] for k in (
        "table_code", "statistic_code", "statistic_label", "time_code", "time_label", "time", "year",
        "region_level", "region_level_label", "region_code", "region_label",
        "value_variable_code", "value_variable_label", "value_unit", "value", "value_raw", "value_flag",
        "value_seq", "row_key")}
    dims: dict[str, str] = {}  # Merkmalscode -> Spaltenname
    statistic = statistic_label = ""
    keys: dict[str, int] = {}
    duplicates = unknown = 0
    width = len(header)
    for lineno, row in enumerate(reader, start=2):
        if not row or (len(row) == 1 and not row[0].strip()):
            continue
        if len(row) != width:
            raise SilverValidationError(f"Zeile {lineno}: {len(row)} statt {width} Felder")
        stat = row[pos["statistics_code"]]
        if not statistic:
            statistic, statistic_label = stat, row[pos["statistics_label"]]
        elif stat != statistic:
            raise SilverValidationError(f"Zeile {lineno}: Statistik {stat} statt {statistic}")
        n = len(cols["row_key"])
        region = (None, None, None, None)
        key_parts = [row[pos["time"]]]
        dim_values: dict[str, tuple[str | None, str]] = {}
        for v in order:
            idx = var_idx[v]
            code = row[idx["code"]]
            if not code:
                continue
            attr, label = row[idx["attribute_code"]] or None, row[idx["attribute_label"]]
            if code in REGION_VARIABLES:
                if region[0] is not None:
                    raise SilverValidationError(f"Zeile {lineno}: zwei Regionalmerkmale ({region[0]}, {code})")
                region = (code, row[idx["label"]], attr, label)
                key_parts.append(f"{code}={attr or ''}")
                continue
            name = dims.get(code)
            if name is None:
                name = column_name(code)
                if name in dims.values():
                    name = f"{name}_{len(dims)}"
                dims[code] = name
                cols[name] = [None] * n
                cols[f"{name}_label"] = [None] * n
            dim_values[name] = (attr, label)
            key_parts.append(f"{code}={attr or ''}")
        for name in dims.values():
            attr, label = dim_values.get(name, (None, None))
            cols[name].append(attr)
            cols[f"{name}_label"].append(label)
        raw = row[pos["value"]]
        value, flag = parse_value(raw)
        if flag == "?":
            unknown += 1
        vv, unit = row[pos["value_variable_code"]], row[pos["value_unit"]]
        key_parts += [vv, unit]
        key = "|".join(key_parts)
        seq = keys.get(key, 0) + 1
        keys[key] = seq
        if seq > 1:
            # GENESIS liefert manche Wertmerkmale mehrfach ohne Unterscheidung im Flatfile
            # (z.B. 61111-0002: Veränderung zum Vormonat und zum Vorjahresmonat, beide "%").
            # Die Reihenfolge im Abruf ist stabil, daher fortlaufende Nummer im Schlüssel.
            duplicates += 1
            key = f"{key}#{seq}"
        time = row[pos["time"]]
        for k, val in (("table_code", table_code), ("statistic_code", stat),
                       ("statistic_label", row[pos["statistics_label"]]),
                       ("time_code", row[pos["time_code"]]), ("time_label", row[pos["time_label"]]),
                       ("time", time), ("year", parse_year(time)),
                       ("region_level", region[0]), ("region_level_label", region[1]),
                       ("region_code", region[2]), ("region_label", region[3]),
                       ("value_variable_code", vv), ("value_variable_label", row[pos["value_variable_label"]]),
                       ("value_unit", unit), ("value", value), ("value_raw", raw), ("value_flag", flag),
                       ("value_seq", seq), ("row_key", key)):
            cols[k].append(val)
    if not cols["row_key"]:
        raise SilverValidationError("Datei enthält keine Datenzeilen")
    notes: list[str] = []
    if duplicates:
        notes.append(f"{duplicates} Werte mit gleicher Merkmalskombination, per value_seq unterschieden")
    if unknown:
        notes.append(f"{unknown} Werte weder Zahl noch bekanntes Sonderzeichen (value_flag '?')")
    return ParsedTable(statistic, statistic_label, cols, list(dims.values()), notes)


def to_arrow(parsed: ParsedTable, lineage: dict[str, Any]):
    """Spalten + Herkunft als ``pyarrow.Table`` mit festen Typen."""
    import pyarrow as pa

    types: dict[str, Any] = {"year": pa.int32(), "value": pa.float64(), "value_seq": pa.int32()}
    arrays, fields = [], []
    for name, values in parsed.columns.items():
        t = types.get(name, pa.string())
        arrays.append(pa.array(values, type=t))
        fields.append(pa.field(name, t, nullable=name not in {"table_code", "row_key"}))
    return add_lineage(pa.Table.from_arrays(arrays, schema=pa.schema(fields)), lineage)


def add_lineage(data: Any, lineage: dict[str, Any]) -> Any:
    """Herkunftsspalten (Rohdatei, Prüfsumme, Zeiten) an eine ``pyarrow.Table`` anhängen."""
    import pyarrow as pa

    ts = pa.timestamp("us", tz="UTC")
    extra = [
        ("source_database", pa.string(), lineage.get("database")),
        ("source_object_key", pa.string(), lineage.get("object_key")),
        ("source_sha256", pa.string(), lineage.get("sha256")),
        ("source_fetch_id", pa.int64(), lineage.get("fetch_id")),
        ("retrieved_at", ts, lineage.get("retrieved_at")),
        ("source_updated", pa.date32(), lineage.get("source_updated")),
        ("loaded_at", ts, lineage.get("loaded_at") or datetime.now(timezone.utc)),
    ]
    for name, t, value in extra:
        data = data.append_column(pa.field(name, t), pa.repeat(pa.scalar(value, t), data.num_rows))
    return data


# --------------------------------------------------------------------- catalog
def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name) or default


def catalog_properties() -> dict[str, str]:
    """PyIceberg-Einstellungen aus der Umgebung (``ICEBERG_*``, ``S3_*``)."""
    props = {
        "uri": _env("ICEBERG_CATALOG_URI", "http://localhost:8181/catalog"),
        "warehouse": _env("ICEBERG_WAREHOUSE", "statista"),
        "py-io-impl": "pyiceberg.io.pyarrow.PyArrowFileIO",
        "s3.path-style-access": "true",
        "s3.region": _env("S3_REGION", "us-east-1"),
    }
    for key, env in (("s3.endpoint", "S3_ENDPOINT_URL"), ("s3.access-key-id", "S3_ACCESS_KEY"),
                     ("s3.secret-access-key", "S3_SECRET_KEY")):
        if os.environ.get(env):
            props[key] = os.environ[env]
    return props


def load_catalog(properties: dict[str, str] | None = None) -> Any:
    """REST-Katalog (Lakekeeper), oder SQL-Katalog wenn ``uri`` mit ``sqlite``/``postgresql`` beginnt.

    Lakekeeper meldet in der Tabellenkonfiguration seinen eigenen S3-Endpunkt und
    temporäre Zugangsdaten. Python-Clients (in Docker: ``http://rustfs:9000``) nutzen
    stattdessen immer ihre eigenen ``s3.*``-Einstellungen.
    """
    props = {**catalog_properties(), **(properties or {})}
    uri = props["uri"]
    if uri.startswith(("sqlite", "postgresql")):
        from pyiceberg.catalog.sql import SqlCatalog

        return SqlCatalog("statista", **props)

    from pyiceberg.catalog.rest import RestCatalog
    from pyiceberg.io import load_file_io

    local = {k: v for k, v in props.items() if k.startswith("s3.") or k == "py-io-impl"}

    class _Catalog(RestCatalog):
        def _load_file_io(self, properties: Any = None, location: str | None = None) -> Any:
            merged = {**self.properties, **(properties or {})}
            if "s3.access-key-id" in local:
                # Vom Katalog ausgegebene Sitzungsschlüssel passen nicht zu den eigenen Zugangsdaten
                merged.pop("s3.session-token", None)
            return load_file_io({**merged, **local}, location)

    return _Catalog("statista", **props)


def warehouse_storage(bucket: str, s3_endpoint: str, settings: Any) -> dict[str, Any]:
    """Speicherprofil des Warehouse.

    ``endpoint`` muss für Lakekeeper *und* für den Browser (Analyze in der
    Lakekeeper-Oberfläche) erreichbar sein; deshalb läuft Lakekeeper im Netz von
    rustfs und die Adresse ist ``http://localhost:9000``. Über STS holt Lakekeeper
    bei RustFS kurzlebige Zugangsdaten und gibt sie an Clients weiter (der Browser
    hat keine eigenen). Python-Clients nutzen weiter ihre eigenen ``S3_*``-Werte.
    """
    return {
        "storage-profile": {
            "type": "s3", "bucket": bucket, "endpoint": s3_endpoint, "region": settings.region,
            "path-style-access": True, "flavor": "s3-compat",
            "sts-enabled": True, "sts-endpoint": s3_endpoint, "remote-signing-enabled": False,
        },
        "storage-credential": {"type": "s3", "credential-type": "access-key",
                               "access-key-id": settings.access_key, "secret-access-key": settings.secret_key},
    }


def _needs_update(current: dict[str, Any], wanted: dict[str, Any]) -> bool:
    norm = lambda v: v.rstrip("/") if isinstance(v, str) else v  # noqa: E731
    return any(norm(current.get(k)) != norm(v) for k, v in wanted.items() if k != "type")


def ensure_warehouse(*, bucket: str | None = None, s3_endpoint: str | None = None,
                     http: Any = None) -> str:
    """Lakekeeper einrichten: Bootstrap, Bucket ``warehouse``, Warehouse anlegen oder Speicherprofil angleichen.

    ``s3_endpoint`` ist die Speicheradresse aus Sicht von Lakekeeper und Browser:
    ``ICEBERG_S3_ENDPOINT``, Standard ``http://localhost:9000``.
    """
    import httpx

    from .storage import RawStore, S3Settings

    props = catalog_properties()
    warehouse = props["warehouse"]
    base = re.sub(r"/catalog/?$", "", props["uri"].rstrip("/"))
    bucket = bucket or _env("S3_BUCKET_WAREHOUSE", "warehouse")
    s3_endpoint = s3_endpoint or _env("ICEBERG_S3_ENDPOINT", "http://localhost:9000")
    settings = S3Settings.from_env()
    settings.bucket = bucket
    storage = warehouse_storage(bucket, s3_endpoint, settings)
    client = http or httpx.Client(timeout=30.0, trust_env=False)
    try:
        info = client.get(f"{base}/management/v1/info")
        if info.status_code == 200 and not info.json().get("bootstrapped", True):
            client.post(f"{base}/management/v1/bootstrap", json={"accept-terms-of-use": True}).raise_for_status()
            log.info("Lakekeeper initialisiert")
        existing = client.get(f"{base}/management/v1/warehouse")
        existing.raise_for_status()
        found = [w for w in existing.json().get("warehouses", []) if w.get("name") == warehouse]
        if found:
            current = found[0].get("storage-profile", {})
            if _needs_update(current, storage["storage-profile"]):
                wid = found[0].get("warehouse-id") or found[0].get("id")
                resp = client.post(f"{base}/management/v1/warehouse/{wid}/storage", json=storage)
                if resp.status_code >= 400:
                    raise RuntimeError(f"Speicherprofil anpassen fehlgeschlagen ({resp.status_code}): {resp.text}")
                log.info("Warehouse %s: Speicherprofil angepasst (Endpunkt %s, STS an)", warehouse, s3_endpoint)
            return warehouse
        RawStore(settings).ensure_bucket()
        resp = client.post(f"{base}/management/v1/warehouse", json={"warehouse-name": warehouse, **storage})
        if resp.status_code >= 400:
            raise RuntimeError(f"Warehouse anlegen fehlgeschlagen ({resp.status_code}): {resp.text} "
                               f"– erreicht Lakekeeper den Objektspeicher unter {s3_endpoint}?")
        log.info("Warehouse %s auf Bucket %s angelegt", warehouse, bucket)
        return warehouse
    finally:
        if http is None:
            client.close()


# ----------------------------------------------------------------------- write
def _variant_of(key: str, table: str) -> str | None:
    name = key.rsplit("/", 1)[-1]
    m = re.match(re.escape(table) + r"\.([0-9a-f]{8})\.", name)
    return m.group(1) if m else None


@dataclass
class LoadResult:
    iceberg_table: str
    mode: str
    rows: int
    snapshot_id: int | None
    warnings: list[str] = field(default_factory=list)


def write_table(catalog: Any, database: str, table_code: str, parsed: ParsedTable | eurostat.ParsedDataset, data: Any,
                *, upsert: bool = False) -> LoadResult:
    """Eine umgewandelte Rohdatei in die Iceberg-Tabelle der Statistik schreiben."""
    from pyiceberg.exceptions import NoSuchTableError
    from pyiceberg.expressions import EqualTo

    namespace, name = iceberg_table_name(database, parsed.statistic)
    ident = f"{namespace}.{name}"
    catalog.create_namespace_if_not_exists(namespace)
    try:
        tbl = catalog.load_table(ident)
    except NoSuchTableError:
        tbl = catalog.create_table(ident, schema=data.schema, properties={
            "write.parquet.compression-codec": "zstd",
            "comment": f"{parsed.statistic} {parsed.statistic_label}".strip(),
        })
        with tbl.update_spec() as spec:
            spec.add_identity("table_code")
        log.info("Iceberg-Tabelle %s angelegt", ident)
    # Neue Merkmale → neue Spalten (Schema-Evolution); fehlende Spalten bleiben NULL
    names = set(tbl.schema().column_names)
    if any(f.name not in names for f in data.schema):
        with tbl.update_schema() as upd:
            upd.union_by_name(data.schema)
        log.info("%s: neue Spalten %s", ident, [f.name for f in data.schema if f.name not in names])
    data = _align(tbl, data)
    props = {"statista.table": table_code, "statista.source": str(data["source_object_key"][0])}
    if upsert:
        _merge_partition(tbl, table_code, data, props)
        mode = "upsert"
    else:
        with warnings.catch_warnings():  # "Delete operation did not match any records" beim Erstladen
            warnings.filterwarnings("ignore", message="Delete operation did not match")
            tbl.overwrite(data, overwrite_filter=EqualTo("table_code", table_code), snapshot_properties=props)
        mode = "overwrite"
    snap = tbl.current_snapshot()
    return LoadResult(ident, mode, data.num_rows, snap.snapshot_id if snap else None, list(parsed.warnings))


def _merge_partition(tbl: Any, table_code: str, data: Any, props: dict[str, str]) -> None:
    """Zeilen mit bekanntem ``row_key`` ersetzen, neue anfügen, alle übrigen behalten.

    ``Table.upsert`` von PyIceberg baut je Zeile einen Filterausdruck, die Laufzeit wächst
    dadurch überproportional (3.000 Zeilen: 18 s). Hier wird die Partition einmal gelesen,
    in Arrow zusammengeführt und in einem Snapshot ersetzt; zersplitterte Dateien entstehen nicht.
    """
    import pyarrow as pa
    import pyarrow.compute as pc
    from pyiceberg.expressions import EqualTo

    row_filter = EqualTo("table_code", table_code)
    current = _align(tbl, tbl.scan(row_filter=row_filter).to_arrow())
    replaced = pc.is_in(current["row_key"], value_set=data["row_key"].combine_chunks())
    merged = pa.concat_tables([current.filter(pc.invert(replaced)), data])
    with warnings.catch_warnings():  # noch keine Zeilen dieser Tabelle vorhanden
        warnings.filterwarnings("ignore", message="Delete operation did not match")
        tbl.overwrite(merged, overwrite_filter=row_filter, snapshot_properties=props)


def _align(tbl: Any, data: Any) -> Any:
    """Spalten in Tabellenreihenfolge, fehlende als NULL ergänzen."""
    import pyarrow as pa

    target = tbl.schema().as_arrow()
    cols = []
    for f in target:
        if f.name in data.column_names:
            cols.append(data[f.name].cast(f.type))
        else:
            cols.append(pa.nulls(data.num_rows, type=f.type))
    return pa.Table.from_arrays(cols, schema=target)


# ------------------------------------------------------------------------- run
@dataclass
class SilverStats:
    ok: int = 0
    skipped: int = 0
    failed: int = 0
    rows: int = 0
    tables: set[str] = field(default_factory=set)
    failures: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (f"Silver: {self.ok} Dateien übernommen ({self.rows} Zeilen, {len(self.tables)} Iceberg-Tabellen), "
                f"{self.skipped} übersprungen, {self.failed} Fehler")


class SilverLoader:
    """Übernimmt alle noch nicht verarbeiteten Rohdateien aus ``ingest.fetch_log``."""

    def __init__(self, store: Any, state: Any, catalog: Any,
                 should_stop: Callable[[], bool] = lambda: False) -> None:
        self.store = store
        self.state = state
        self.catalog = catalog
        self.should_stop = should_stop
        self._codelists: dict[str, dict[str, str]] = {}

    def run(self, *, retry_errors: bool = False, database: str | None = None, table: str | None = None,
            fetch_ids: list[int] | None = None) -> SilverStats:
        self.state.migrate()
        pending = self.state.silver_pending(retry_errors=retry_errors, database=database, table=table,
                                           fetch_ids=fetch_ids)
        stats = SilverStats()
        # Je Tabelle zählt nur der jüngste Vollabruf; ältere sind überholt.
        latest_full: dict[tuple[str, str], int] = {}
        for f in pending:
            if _variant_of(f["s3_key"], f["table_code"]) is None:
                latest_full[(f["database"], f["table_code"])] = f["id"]
        log.info("Silver: %d neue Rohdateien", len(pending))
        for f in pending:
            if self.should_stop():
                break
            db, code = f["database"], f["table_code"]
            variant = _variant_of(f["s3_key"], code)
            newest = self.state.silver_last_full(db, code)
            superseded = (variant is None and latest_full.get((db, code)) != f["id"]) or (
                newest is not None and f["finished_at"] is not None and f["finished_at"] < newest)
            if superseded:
                self.state.silver_record(f["id"], db, code, "skipped", variant=variant,
                                         error="durch neueren Abruf überholt")
                stats.skipped += 1
                continue
            try:
                result = self.load_fetch(f, variant)
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"
                self.state.silver_record(f["id"], db, code, "error", variant=variant, error=msg[:2000])
                stats.failed += 1
                stats.failures.append(f"{db} {code}: {msg}")
                log.warning("Silver %s %s: %s", db, code, msg)
                continue
            self.state.silver_record(f["id"], db, code, "ok", iceberg_table=result.iceberg_table,
                                     mode=result.mode, variant=variant, rows=result.rows,
                                     snapshot_id=result.snapshot_id,
                                     error="; ".join(result.warnings) or None)
            stats.ok += 1
            stats.rows += result.rows
            stats.tables.add(result.iceberg_table)
            log.info("Silver %s %s → %s (%s, %d Zeilen)", db, code, result.iceberg_table, result.mode, result.rows)
        log.info(stats.summary())
        return stats

    def load_fetch(self, f: dict[str, Any], variant: str | None = None) -> LoadResult:
        content, _ = self.store.get(f["s3_key"])
        lineage = {
            "database": f["database"], "object_key": f["s3_key"], "sha256": f.get("sha256"),
            "fetch_id": f["id"], "retrieved_at": f.get("finished_at"), "source_updated": f.get("source_updated"),
        }
        if f.get("format") == eurostat.FORMAT:
            dataset = eurostat.parse_sdmx_csv(content, f["table_code"], title=self._title(f["s3_key"], variant),
                                              labels=self._labels)
            return write_table(self.catalog, f["database"], f["table_code"], dataset,
                               add_lineage(dataset.data, lineage), upsert=variant is not None)
        parsers = {ezb.FORMAT: ezb.parse, smard.FORMAT: smard.parse, bundesbank.FORMAT: bundesbank.parse}
        if f.get("format") in parsers:
            parser = parsers[f["format"]]
            dataset = parser(content, f["table_code"], title=self._title(f["s3_key"], variant))
            return write_table(self.catalog, f["database"], f["table_code"], dataset,
                               add_lineage(dataset.data, lineage), upsert=variant is not None)
        if f.get("format") in energie.FORMATS:
            dataset = energie.parse(f["format"], content, f["table_code"], title=self._title(f["s3_key"], variant))
            return write_table(self.catalog, f["database"], f["table_code"], dataset,
                               add_lineage(dataset.data, lineage), upsert=variant is not None)
        parsed = parse_flatfile(read_flatfile(content), f["table_code"])
        expected = f.get("statistic_code")
        if expected and expected != parsed.statistic:
            parsed.warnings.append(f"Statistik laut Datei {parsed.statistic}, laut Abruf {expected}")
        data = to_arrow(parsed, lineage)
        return write_table(self.catalog, f["database"], f["table_code"], parsed, data, upsert=variant is not None)

    def _labels(self, dimension: str) -> dict[str, str]:
        """Bezeichnungen eines Eurostat-Merkmals aus dem Rohdaten-Bucket (je Lauf einmal gelesen)."""
        if dimension not in self._codelists:
            try:
                content, _ = self.store.get(eurostat.codelist_key(dimension))
                self._codelists[dimension] = eurostat.parse_codelist(content)
            except Exception as exc:  # Bezeichnungen sind Beiwerk, die Codes reichen
                log.warning("Bezeichnungen zu %s fehlen: %s", dimension, exc)
                self._codelists[dimension] = {}
        return self._codelists[dimension]

    def _title(self, key: str, variant: str | None) -> str:
        meta_key = key.rsplit("/", 1)[0] + (f"/_meta.{variant}.json" if variant else "/_meta.json")
        try:
            return json.loads(self.store.get(meta_key)[0]).get("label") or ""
        except Exception:  # noqa: BLE001 - Titel fehlt, Code reicht
            return ""


# ----------------------------------------------------------------- maintenance
def maintain(catalog: Any, *, older_than_days: int = 7, retain_last: int = 3,
             compact_min_files: int = 8, orphan_days: float = 7) -> list[str]:
    """Zersplitterte Partitionen neu schreiben, alte Snapshots ablaufen lassen, verwaiste Dateien löschen.

    Partitionen ab ``compact_min_files`` Dateien werden in eine Datei zusammengeschrieben.
    PyIceberg entfernt abgelaufene Snapshots nur aus den Metadaten; ihre Dateien löscht
    :func:`remove_orphan_files`, sobald sie älter als ``orphan_days`` sind.
    """
    from pyiceberg.expressions import EqualTo

    report = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    for namespace in catalog.list_namespaces():
        for ident in catalog.list_tables(namespace):
            tbl = catalog.load_table(ident)
            name = ".".join(ident)
            files = tbl.inspect.files().select(["partition"]).to_pylist()
            counts: dict[str, int] = {}
            for row in files:
                code = (row["partition"] or {}).get("table_code")
                counts[code] = counts.get(code, 0) + 1
            for code, n in counts.items():
                if code is not None and n >= compact_min_files:
                    data = tbl.scan(row_filter=EqualTo("table_code", code)).to_arrow()
                    tbl.overwrite(data, overwrite_filter=EqualTo("table_code", code),
                                  snapshot_properties={"statista.maintenance": "compact"})
                    report.append(f"{name}: Partition {code} verdichtet ({n} Dateien → 1)")
            snaps = sorted(tbl.metadata.snapshots, key=lambda s: s.timestamp_ms)
            keep = {s.snapshot_id for s in snaps[-retain_last:]}
            current = tbl.current_snapshot()
            if current:
                keep.add(current.snapshot_id)
            old = [s.snapshot_id for s in snaps
                   if s.snapshot_id not in keep and s.timestamp_ms < cutoff.timestamp() * 1000]
            if old:
                tbl.maintenance.expire_snapshots().by_ids(old).commit()
                report.append(f"{name}: {len(old)} Snapshots abgelaufen")
            count, size = remove_orphan_files(catalog.load_table(ident), older_than_days=orphan_days)
            if count:
                report.append(f"{name}: {count} verwaiste Dateien gelöscht ({size / 1e6:.1f} MB)")
    return report


def _snapshot_files(tbl: Any) -> set[str]:
    """Manifeste, Daten- und Löschdateien aller noch vorhandenen Snapshots."""
    files: set[str] = set()
    for snap in tbl.metadata.snapshots:
        files.add(snap.manifest_list)
        for manifest in snap.manifests(tbl.io):
            files.add(manifest.manifest_path)
            for entry in manifest.fetch_manifest_entry(tbl.io, discard_deleted=True):
                files.add(entry.data_file.file_path)
    return files


def remove_orphan_files(tbl: Any, *, older_than_days: float = 7) -> tuple[int, int]:
    """Dateien im Tabellenverzeichnis löschen, die kein Snapshot mehr braucht; liefert (Anzahl, Bytes).

    Jüngere Dateien bleiben liegen: Sie können zu einem Schreibvorgang gehören, der noch läuft.
    Zur Sicherheit wird nichts gelöscht, wenn benötigte Dateien in der Auflistung fehlen,
    denn dann passen Pfade und Auflistung nicht zusammen.
    """
    from pyarrow.fs import FileSelector, FileType

    location = tbl.metadata.location.rstrip("/")
    scheme, netloc, root = tbl.io.parse_location(location)
    fs = tbl.io.fs_by_scheme(scheme, netloc)
    listed = {f.path: f for f in fs.get_file_info(FileSelector(root, recursive=True, allow_not_found=True))
              if f.type == FileType.File}
    # Erst auflisten, dann den aktuellen Stand lesen: Schreibt gerade jemand, fehlen dessen
    # Dateien in ``listed`` und es wird abgebrochen statt gelöscht.
    tbl.refresh()
    path_of = lambda uri: tbl.io.parse_location(uri)[2]  # noqa: E731
    needed = {path_of(p) for p in _snapshot_files(tbl)}
    missing = needed - listed.keys()
    if missing:
        log.warning("%s: %d benötigte Dateien nicht unter %s gefunden, räume nicht auf",
                    ".".join(tbl.name()), len(missing), location)
        return 0, 0
    meta = tbl.metadata
    needed |= {path_of(p) for p in (
        tbl.metadata_location, *(e.metadata_file for e in meta.metadata_log),
        *(s.statistics_path for s in (*meta.statistics, *meta.partition_statistics)))}
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    count = size = 0
    for path, info in listed.items():
        if path in needed or info.mtime is None or info.mtime >= cutoff:
            continue
        fs.delete_file(path)
        count += 1
        size += info.size or 0
    return count, size


def maintain_from_env() -> list[str]:
    """Bereinigung mit ``STATISTA_MAINTAIN_DAYS`` (Standard 7 Tage) auf dem Katalog aus der Umgebung."""
    days = maintain_days()
    return maintain(load_catalog(), older_than_days=int(days), orphan_days=max(days, 1))


def maintain_days() -> float:
    """Aufbewahrung alter Stände in Tagen; 0 schaltet die automatische Bereinigung ab."""
    return float(os.environ.get("STATISTA_MAINTAIN_DAYS") or 7)


def silver_enabled() -> bool:
    return os.environ.get("STATISTA_SILVER_AUTO", "0").lower() in {"1", "true", "ja", "yes"}


def run_from_env(*, retry_errors: bool = False, database: str | None = None, table: str | None = None,
                 fetch_ids: list[int] | None = None, should_stop: Callable[[], bool] = lambda: False,
                 setup: bool = True) -> SilverStats:
    from .state import FetchLog
    from .storage import RawStore

    if setup and not catalog_properties()["uri"].startswith(("sqlite", "postgresql")):
        ensure_warehouse()
    state = FetchLog()
    try:
        return SilverLoader(RawStore(), state, load_catalog(), should_stop=should_stop).run(
            retry_errors=retry_errors, database=database, table=table, fetch_ids=fetch_ids)
    finally:
        state.close()


__all__ = ["SilverLoader", "SilverValidationError", "parse_flatfile", "read_flatfile", "to_arrow",
           "write_table", "load_catalog", "ensure_warehouse", "maintain", "maintain_from_env",
           "remove_orphan_files", "run_from_env"]
