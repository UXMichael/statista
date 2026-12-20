"""Abrufstatus in PostgreSQL: welche Tabelle wurde wann geholt und wo liegt sie.

Das Schema ``ingest`` legt ``docker/postgres/init.sql`` an; :meth:`FetchLog.migrate`
erzeugt es zur Sicherheit ebenfalls (idempotent). Rohdaten selbst liegen nie in
Postgres, nur Verweise auf den Objektspeicher.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime
from typing import Any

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

CREATE OR REPLACE VIEW ingest.latest_fetch AS
SELECT DISTINCT ON (database, table_code) *
FROM ingest.fetch_log
WHERE status = 'ok'
ORDER BY database, table_code, finished_at DESC;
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

    def migrate(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)

    # ------------------------------------------------------------------ runs
    def start_run(self, databases: list[str], since: date | None) -> uuid.UUID:
        run_id = uuid.uuid4()
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ingest.runs (id, since, databases) VALUES (%s, %s, %s)",
                (run_id, since, databases),
            )
        return run_id

    def update_run(self, run_id: uuid.UUID, **fields: Any) -> None:
        allowed = {"tables_planned", "ok", "skipped", "failed", "finished_at"}
        cols = [k for k in fields if k in allowed]
        if not cols:
            return
        sets = ", ".join(f"{c} = %s" for c in cols)
        with self.conn.cursor() as cur:
            cur.execute(f"UPDATE ingest.runs SET {sets} WHERE id = %s", [fields[c] for c in cols] + [run_id])

    # --------------------------------------------------------------- fetches
    def last_ok(self, database: str, table: str) -> datetime | None:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT max(finished_at) FROM ingest.fetch_log "
                "WHERE database = %s AND table_code = %s AND status = 'ok'",
                (database, table),
            )
            row = cur.fetchone()
        return row[0] if row else None

    def begin(self, run_id: uuid.UUID, database: str, statistic: str | None, table: str,
              source_updated: date | None, format: str) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ingest.fetch_log (run_id, database, statistic_code, table_code, "
                "source_updated, format, status) VALUES (%s, %s, %s, %s, %s, %s, 'running') RETURNING id",
                (run_id, database, statistic, table, source_updated, format),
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
