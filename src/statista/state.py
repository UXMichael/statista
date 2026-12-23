"""Abrufstatus in PostgreSQL: welche Tabelle wurde wann geholt und wo liegt sie.

Schema ``ingest``:

- ``runs``       ein Eintrag je Lauf (CLI, Oberfläche oder Zeitplan)
- ``fetch_log``  ein Eintrag je Tabellenabruf mit S3-Schlüssel
- ``schedules``  geplante Importe für die Oberfläche
- ``catalog``    zwischengespeicherter Tabellenkatalog beider Datenbanken
- ``silver_log`` welche Rohdatei wann in welche Iceberg-Tabelle (Silver) übernommen wurde

:meth:`FetchLog.migrate` legt alles idempotent an und ergänzt neue Spalten in
bestehenden Datenbanken. Rohdaten selbst liegen nie in Postgres.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime
from typing import Any, Iterable

from .sources import SOURCES

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS ingest;

CREATE TABLE IF NOT EXISTS ingest.runs (
    id             uuid PRIMARY KEY,
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    since          date,
    databases      text[] NOT NULL,
    tables_planned integer,
    ok             integer NOT NULL DEFAULT 0,
    skipped        integer NOT NULL DEFAULT 0,
    failed         integer NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ingest.fetch_log (
    id              bigserial PRIMARY KEY,
    run_id          uuid REFERENCES ingest.runs(id),
    database        text NOT NULL,
    statistic_code  text,
    table_code      text NOT NULL,
    source_updated  date,
    format          text NOT NULL,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    status          text NOT NULL CHECK (status IN ('running', 'ok', 'no_data', 'error')),
    s3_bucket       text,
    s3_key          text,
    bytes           bigint,
    sha256          text,
    error           text
);

CREATE INDEX IF NOT EXISTS fetch_log_table_idx
    ON ingest.fetch_log (database, table_code, finished_at DESC);
CREATE INDEX IF NOT EXISTS fetch_log_run_idx ON ingest.fetch_log (run_id);

ALTER TABLE ingest.runs ADD COLUMN IF NOT EXISTS status  text;
-- Läufe aus der Zeit vor der Statusspalte: fertig, wenn sie ein Ende haben
UPDATE ingest.runs SET status = CASE WHEN finished_at IS NULL THEN 'cancelled' ELSE 'ok' END
    WHERE status IS NULL;
ALTER TABLE ingest.runs ALTER COLUMN status SET DEFAULT 'running';
ALTER TABLE ingest.runs ALTER COLUMN status SET NOT NULL;
ALTER TABLE ingest.runs ADD COLUMN IF NOT EXISTS trigger text NOT NULL DEFAULT 'cli';
ALTER TABLE ingest.runs ADD COLUMN IF NOT EXISTS bytes   bigint;
UPDATE ingest.runs r SET bytes = coalesce((SELECT sum(f.bytes) FROM ingest.fetch_log f
    WHERE f.run_id = r.id AND f.status = 'ok'), 0) WHERE r.bytes IS NULL;
ALTER TABLE ingest.runs ALTER COLUMN bytes SET DEFAULT 0;
ALTER TABLE ingest.runs ALTER COLUMN bytes SET NOT NULL;
ALTER TABLE ingest.runs ADD COLUMN IF NOT EXISTS error   text;
-- Gefilterte Abrufe (nur ein Kreis, nur einige Jahre …) tragen den Hash ihrer Filter; NULL = ganze Tabelle.
-- Ältere Einträge bekommen ihn aus dem Dateinamen <tabelle>.<hash>.<format>
ALTER TABLE ingest.fetch_log ADD COLUMN IF NOT EXISTS variant text;
UPDATE ingest.fetch_log SET variant = substring(s3_key from '[.]([0-9a-f]{8})[.][^/]+$')
    WHERE variant IS NULL AND s3_key ~ '[.][0-9a-f]{8}[.][^/]+$';


CREATE OR REPLACE VIEW ingest.latest_fetch AS
SELECT DISTINCT ON (database, table_code) *
FROM ingest.fetch_log
WHERE status = 'ok'
ORDER BY database, table_code, finished_at DESC;

CREATE TABLE IF NOT EXISTS ingest.schedules (
    id          serial PRIMARY KEY,
    name        text NOT NULL,
    cron        text NOT NULL,
    mode        text NOT NULL CHECK (mode IN ('modified', 'tables', 'catalog')),
    databases   text[] NOT NULL,
    months      integer,
    selection   text NOT NULL DEFAULT '',
    tables      text[] NOT NULL DEFAULT '{}',
    params      jsonb NOT NULL DEFAULT '{}',
    enabled     boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now(),
    last_run_at timestamptz,
    last_run_id uuid
);

CREATE TABLE IF NOT EXISTS ingest.catalog (
    database    text NOT NULL,
    code        text NOT NULL,
    content     text,
    time_range  text,
    refreshed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (database, code)
);
ALTER TABLE ingest.catalog ADD COLUMN IF NOT EXISTS value_count bigint;
CREATE INDEX IF NOT EXISTS catalog_search_idx ON ingest.catalog
    USING gin (to_tsvector('german', coalesce(content, '')));

CREATE TABLE IF NOT EXISTS ingest.silver_log (
    id             bigserial PRIMARY KEY,
    fetch_id       bigint NOT NULL REFERENCES ingest.fetch_log(id),
    database       text NOT NULL,
    table_code     text NOT NULL,
    iceberg_table  text,
    mode           text,
    variant        text,
    rows           bigint,
    snapshot_id    bigint,
    status         text NOT NULL CHECK (status IN ('ok', 'skipped', 'error')),
    error          text,
    loaded_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS silver_log_fetch_idx ON ingest.silver_log (fetch_id);
"""


def dsn_from_env() -> str:
    """``DATABASE_URL`` oder die üblichen ``PG*``/``POSTGRES_*``-Variablen."""
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER") or os.environ.get("POSTGRES_USER", "statista")
    password = os.environ.get("PGPASSWORD") or os.environ.get("POSTGRES_PASSWORD", "")
    db = os.environ.get("PGDATABASE") or os.environ.get("POSTGRES_DB", "statista")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


class FetchLog:
    def __init__(self, dsn: str | None = None, connection: Any = None) -> None:
        if connection is None:
            try:
                import psycopg
            except ImportError as exc:  # pragma: no cover
                raise ImportError("psycopg fehlt: `uv sync --extra storage`") from exc
            connection = psycopg.connect(dsn or dsn_from_env(), autocommit=True)
        self.conn = connection

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "FetchLog":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def migrate(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)

    def _rows(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            if cur.description is None:
                return []
            cols = [c.name for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    # ------------------------------------------------------------------ runs
    def start_run(self, databases: list[str], since: date | None, trigger: str = "cli") -> uuid.UUID:
        run_id = uuid.uuid4()
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ingest.runs (id, since, databases, trigger) VALUES (%s, %s, %s, %s)",
                (run_id, since, databases, trigger),
            )
        return run_id

    def update_run(self, run_id: uuid.UUID, **fields: Any) -> None:
        allowed = {"tables_planned", "ok", "skipped", "failed", "finished_at", "status", "bytes", "error"}
        cols = [k for k in fields if k in allowed]
        if not cols:
            return
        sets = ", ".join(f"{c} = %s" for c in cols)
        with self.conn.cursor() as cur:
            cur.execute(f"UPDATE ingest.runs SET {sets} WHERE id = %s", [fields[c] for c in cols] + [run_id])

    def runs(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM ingest.runs ORDER BY started_at DESC LIMIT %s", (limit,))

    def run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM ingest.runs WHERE id = %s", (run_id,))
        return rows[0] if rows else None

    def mark_orphaned_runs(self) -> None:
        """Beim Start: Läufe, die beim letzten Beenden noch liefen, als abgebrochen markieren."""
        with self.conn.cursor() as cur:
            cur.execute("UPDATE ingest.fetch_log SET status = 'error', error = 'abgebrochen', "
                        "finished_at = now() WHERE status = 'running'")
            cur.execute("UPDATE ingest.runs SET status = 'cancelled', finished_at = now() "
                        "WHERE status = 'running'")

    # ---------------------------------------------------------------- silver
    def silver_pending(self, *, retry_errors: bool = False, database: str | None = None,
                       table: str | None = None, fetch_ids: list[int] | None = None) -> list[dict[str, Any]]:
        """Erfolgreiche Abrufe, die noch nicht in Silver übernommen wurden (älteste zuerst).

        Umwandeln lassen sich GENESIS-Flatfiles und das feste Rohformat jeder Quelle. Das Format
        zählt nur zusammen mit der Quelle: ``xlsx`` gibt es auch bei GENESIS, dort ohne Umwandlung.
        """
        fixed = [(name, s.fmt) for name, s in SOURCES.items() if s.fmt]
        done = "('ok', 'skipped')" if retry_errors else "('ok', 'skipped', 'error')"
        sql = ("SELECT f.* FROM ingest.fetch_log f WHERE f.status = 'ok' AND (f.format = 'ffcsv' "
               f"OR (f.database, f.format) IN ({', '.join(['(%s, %s)'] * len(fixed))})) "
               "AND f.s3_key IS NOT NULL AND NOT EXISTS (SELECT 1 FROM ingest.silver_log s "
               f"WHERE s.fetch_id = f.id AND s.status IN {done})")
        params: list[Any] = [v for pair in fixed for v in pair]
        if database:
            sql += " AND f.database = %s"
            params.append(database)
        if table:
            sql += " AND f.table_code = %s"
            params.append(table)
        if fetch_ids is not None:
            sql += " AND f.id = ANY(%s)"
            params.append(list(fetch_ids))
        return self._rows(sql + " ORDER BY f.finished_at, f.id", params)

    def silver_last_full(self, database: str, table: str) -> datetime | None:
        """Abrufzeit der jüngsten vollständigen Tabelle, die schon in Silver steht."""
        rows = self._rows(
            "SELECT max(f.finished_at) AS t FROM ingest.silver_log s JOIN ingest.fetch_log f ON f.id = s.fetch_id "
            "WHERE s.database = %s AND s.table_code = %s AND s.status = 'ok' AND s.variant IS NULL",
            (database, table))
        return rows[0]["t"] if rows else None

    def silver_record(self, fetch_id: int, database: str, table: str, status: str, *,
                      iceberg_table: str | None = None, mode: str | None = None, variant: str | None = None,
                      rows: int | None = None, snapshot_id: int | None = None, error: str | None = None) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ingest.silver_log (fetch_id, database, table_code, iceberg_table, mode, variant, "
                "rows, snapshot_id, status, error) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (fetch_id, database, table, iceberg_table, mode, variant, rows, snapshot_id, status, error))

    def silver_summary(self) -> dict[str, Any]:
        # Je Rohdatei zählt nur der letzte Versuch (ein erneuter Versuch kann einen Fehler beheben)
        rows = self._rows(
            "WITH last AS (SELECT DISTINCT ON (fetch_id) * FROM ingest.silver_log ORDER BY fetch_id, id DESC) "
            "SELECT count(*) FILTER (WHERE status = 'ok') AS ok, count(*) FILTER (WHERE status = 'error') AS errors, "
            "max(loaded_at) AS last_loaded, count(DISTINCT iceberg_table) FILTER (WHERE status = 'ok') AS tables "
            "FROM last")
        return rows[0] if rows else {}

    # --------------------------------------------------------------- fetches
    def last_ok(self, database: str, table: str, variant: str | None = None) -> datetime | None:
        """Letzter erfolgreicher Abruf mit genau diesen Filtern (``None`` = ganze Tabelle)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT max(finished_at) FROM ingest.fetch_log "
                "WHERE database = %s AND table_code = %s AND status = 'ok' AND variant IS NOT DISTINCT FROM %s",
                (database, table, variant),
            )
            row = cur.fetchone()
        return row[0] if row else None

    def begin(self, run_id: uuid.UUID, database: str, statistic: str | None, table: str,
              source_updated: date | None, format: str, variant: str | None = None) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ingest.fetch_log (run_id, database, statistic_code, table_code, "
                "source_updated, format, variant, status) VALUES (%s, %s, %s, %s, %s, %s, %s, 'running') RETURNING id",
                (run_id, database, statistic, table, source_updated, format, variant),
            )
            return cur.fetchone()[0]

    def finish(self, fetch_id: int, status: str, *, bucket: str | None = None, key: str | None = None,
               size: int | None = None, sha256: str | None = None, error: str | None = None) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE ingest.fetch_log SET status = %s, finished_at = now(), s3_bucket = %s, "
                "s3_key = %s, bytes = %s, sha256 = %s, error = %s WHERE id = %s",
                (status, bucket, key, size, sha256, error and error[:2000], fetch_id),
            )

    def fetches(self, *, run_id: str | None = None, database: str | None = None, table: str | None = None,
                status: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        where, params = [], []
        for col, val in (("run_id", run_id), ("database", database), ("status", status)):
            if val:
                where.append(f"{col} = %s")
                params.append(val)
        if table:
            where.append("table_code ILIKE %s")
            params.append(table.replace("*", "%") + ("" if "*" in table else "%"))
        sql = "SELECT * FROM ingest.fetch_log"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT %s"
        return self._rows(sql, params + [limit])

    def fetch(self, fetch_id: int) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM ingest.fetch_log WHERE id = %s", (fetch_id,))
        return rows[0] if rows else None

    def stored_bytes(self) -> int:
        with self.conn.cursor() as cur:
            cur.execute("SELECT coalesce(sum(bytes), 0) FROM ingest.fetch_log WHERE status = 'ok'")
            return int(cur.fetchone()[0])

    def storage_summary(self) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT database, count(*) AS tables, coalesce(sum(bytes), 0) AS bytes, max(finished_at) AS last "
            "FROM ingest.latest_fetch GROUP BY database ORDER BY database")

    # ------------------------------------------------------------- schedules
    def schedules(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM ingest.schedules ORDER BY id")

    def schedule(self, schedule_id: int) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM ingest.schedules WHERE id = %s", (schedule_id,))
        return rows[0] if rows else None

    def add_schedule(self, *, name: str, cron: str, mode: str, databases: list[str], months: int | None,
                     selection: str = "", tables: list[str] | None = None,
                     params: dict[str, Any] | None = None, enabled: bool = True) -> int:
        import json

        rows = self._rows(
            "INSERT INTO ingest.schedules (name, cron, mode, databases, months, selection, tables, params, enabled) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s) RETURNING id",
            (name, cron, mode, databases, months, selection, tables or [], json.dumps(params or {}), enabled))
        return rows[0]["id"]

    def set_schedule_enabled(self, schedule_id: int, enabled: bool) -> None:
        self._rows("UPDATE ingest.schedules SET enabled = %s WHERE id = %s", (enabled, schedule_id))

    def delete_schedule(self, schedule_id: int) -> None:
        self._rows("DELETE FROM ingest.schedules WHERE id = %s", (schedule_id,))

    def schedule_ran(self, schedule_id: int, run_id: Any) -> None:
        self._rows("UPDATE ingest.schedules SET last_run_at = now(), last_run_id = %s WHERE id = %s",
                   (run_id, schedule_id))

    # --------------------------------------------------------------- catalog
    def upsert_catalog(self, database: str, items: list[dict[str, Any]]) -> int:
        with self.conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ingest.catalog (database, code, content, time_range, value_count, refreshed_at) "
                "VALUES (%s, %s, %s, %s, %s, now()) ON CONFLICT (database, code) DO UPDATE SET "
                "content = coalesce(EXCLUDED.content, ingest.catalog.content), "
                "time_range = coalesce(EXCLUDED.time_range, ingest.catalog.time_range), "
                "value_count = coalesce(EXCLUDED.value_count, ingest.catalog.value_count), refreshed_at = now()",
                [(database, str(i.get("Code")), i.get("Content"), i.get("Time"), i.get("ValueCount")) for i in items if i and i.get("Code")],
            )
        return len(items)

    def search_catalog(self, database: str | None, query: str, limit: int = 200) -> list[dict[str, Any]]:
        params: list[Any] = []
        sql = ("SELECT c.*, f.finished_at AS last_fetch, f.id AS last_fetch_id "
               "FROM ingest.catalog c LEFT JOIN ingest.latest_fetch f "
               "ON f.database = c.database AND f.table_code = c.code WHERE true")
        if database:
            sql += " AND c.database = %s"
            params.append(database)
        q = query.strip()
        if q:
            if any(ch.isdigit() or ch == "_" for ch in q.split()[0]) or "*" in q:
                sql += " AND c.code ILIKE %s"
                params.append(q.replace("*", "%") + ("" if "*" in q else "%"))
            else:
                sql += " AND (c.content ILIKE %s OR to_tsvector('german', coalesce(c.content, '')) " \
                       "@@ plainto_tsquery('german', %s))"
                params += [f"%{q}%", q]
        sql += " ORDER BY c.database, c.code LIMIT %s"
        return self._rows(sql, params + [limit])

    def catalog_entry(self, database: str, code: str) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM ingest.catalog WHERE database = %s AND code = %s", (database, code))
        return rows[0] if rows else None

    def catalog_stats(self) -> list[dict[str, Any]]:
        return self._rows("SELECT database, count(*) AS tables, max(refreshed_at) AS refreshed "
                          "FROM ingest.catalog GROUP BY database ORDER BY database")
