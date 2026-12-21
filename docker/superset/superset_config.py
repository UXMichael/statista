"""Superset-Einstellungen für Statista (wird über PYTHONPATH=/app/pythonpath geladen)."""

import os

SECRET_KEY = os.environ["SUPERSET_SECRET_KEY"]

# Eigene Metadaten (Diagramme, Dashboards, Benutzer) in der Postgres-DB "superset"
SQLALCHEMY_DATABASE_URI = (
    "postgresql+psycopg2://{u}:{p}@{h}:5432/{d}".format(
        u=os.environ.get("POSTGRES_USER", "statista"),
        p=os.environ["POSTGRES_PASSWORD"],
        h=os.environ.get("POSTGRES_HOST", "postgres"),
        d=os.environ.get("SUPERSET_DB", "superset"),
    )
)

BABEL_DEFAULT_LOCALE = "de"
LANGUAGES = {
    "de": {"flag": "de", "name": "Deutsch"},
    "en": {"flag": "us", "name": "English"},
}

# Deutsche Zahlenformate (1.234,5)
D3_FORMAT = {"decimal": ",", "thousands": ".", "grouping": [3], "currency": ["", " €"]}

FEATURE_FLAGS = {
    # Jinja in SQL-Datasets, z.B. {{ filter_values('year') }}
    "ENABLE_TEMPLATE_PROCESSING": True,
    "DASHBOARD_CROSS_FILTERS": True,
}

# Große Tabellen: Trino-Abfragen dürfen dauern
SUPERSET_WEBSERVER_TIMEOUT = int(os.environ.get("SUPERSET_WEBSERVER_TIMEOUT", "300"))
SQLLAB_TIMEOUT = 300
ROW_LIMIT = 100_000
SQL_MAX_ROW = 1_000_000

# Karten: deck.gl-Diagramme mit OpenStreetMap-Kacheln (kein Mapbox-Schlüssel nötig).
# Mit MAPBOX_API_KEY in .env stehen zusätzlich die Mapbox-Stile zur Auswahl.
MAPBOX_API_KEY = os.environ.get("MAPBOX_API_KEY", "")

# Nur lokal erreichbar (BIND_ADDR), daher ohne HTTPS-Zwang
TALISMAN_ENABLED = True
WTF_CSRF_ENABLED = True

# Einzelplatz: Zähler für Anmeldeversuche im Speicher reichen
RATELIMIT_STORAGE_URI = "memory://"
