# Apache Superset mit Treibern für Trino (Statista-Daten) und PostgreSQL (eigene Metadaten).
ARG SUPERSET_VERSION=6.1.0
FROM apache/superset:${SUPERSET_VERSION}
USER root
RUN uv pip install --python /app/.venv/bin/python --no-cache "trino[sqlalchemy]>=0.336" "psycopg2-binary>=2.9"
COPY --chmod=755 init.sh /app/docker/statista-init.sh
# Unter Windows ausgecheckt hat das Skript CRLF-Zeilenenden; die Shell findet dann "bash\r" nicht (Exit 127)
RUN sed -i 's/\r$//' /app/docker/statista-init.sh
COPY superset_config.py /app/pythonpath/superset_config.py
USER superset
