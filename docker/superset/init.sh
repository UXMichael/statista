#!/usr/bin/env bash
# Einmalige Einrichtung bei jedem Start (wiederholbar): Metadaten-DB, Admin, Trino-Verbindung.
set -euo pipefail

python - <<'PY'
import os
import psycopg2

conn = psycopg2.connect(host=os.environ.get("POSTGRES_HOST", "postgres"), dbname="postgres",
                        user=os.environ.get("POSTGRES_USER", "statista"),
                        password=os.environ["POSTGRES_PASSWORD"])
conn.autocommit = True
name = os.environ.get("SUPERSET_DB", "superset")
with conn.cursor() as cur:
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
    if not cur.fetchone():
        cur.execute(f'CREATE DATABASE "{name}"')
        print(f"Datenbank {name} angelegt")
PY

superset db upgrade
superset fab create-admin \
  --username "${SUPERSET_ADMIN_USER:-admin}" \
  --firstname Statista --lastname Admin \
  --email "${SUPERSET_ADMIN_EMAIL:-admin@localhost}" \
  --password "${SUPERSET_ADMIN_PASSWORD:?SUPERSET_ADMIN_PASSWORD in .env setzen}" || true
superset init
# Verbindung zu Trino (Katalog "iceberg" = Silver-Schicht); legt an oder aktualisiert
superset set-database-uri --database_name "Statista (Trino)" --uri "trino://superset@trino:8080/iceberg"
echo "Superset bereit"
