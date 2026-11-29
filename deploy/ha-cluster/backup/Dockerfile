# Контейнер резервних копій: pg_dump/pg_restore тієї ж версії, що кластер, age і пакет dronewatch. Збирати з кореня репозиторію:
#   docker build -f deploy/ha-cluster/backup/Dockerfile -t dw-backup:16 .
FROM postgres:16
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv age ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/dw-venv
WORKDIR /opt/dw-src
COPY pyproject.toml .
COPY src src
RUN /opt/dw-venv/bin/pip install --no-cache-dir ".[postgres]"
COPY deploy/ha-cluster/backup/entrypoint.sh /opt/dw/entrypoint.sh
RUN chmod 0755 /opt/dw/entrypoint.sh && install -d -m 0700 -o postgres -g postgres /backups
ENV PATH=/opt/dw-venv/bin:$PATH PYTHONUNBUFFERED=1
USER postgres
ENTRYPOINT ["/opt/dw/entrypoint.sh"]
