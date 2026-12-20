-- Läuft einmal beim ersten Start des Postgres-Containers (leeres Volume).
-- Das Schema "ingest" für den Abrufstatus legt der Client selbst an (statista ingest).

-- Eigene Datenbank für den späteren Iceberg-Katalog (z.B. Lakekeeper oder JDBC-Katalog).
CREATE DATABASE iceberg_catalog;
