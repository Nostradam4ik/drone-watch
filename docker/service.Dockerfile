# Збирати з кореня репозиторію: docker build -f docker/service.Dockerfile .
FROM python:3.15-slim AS service
WORKDIR /app
# Залежності: лише зафіксовані версії з перевіркою хешів (requirements-lock.txt), тож новий чи підмінений реліз у збірку сам
# не зайде. Окремий шар: перезбирається лише при зміні lock, а не коду. У lock є extra redis (спільні сесії, HA) і postgres (HA
# на двох вузлах); на роботу однієї копії на SQLite обидва не впливають
COPY requirements-lock.txt .
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements-lock.txt
COPY pyproject.toml .
COPY src src
# Збірник (setuptools) теж із lock, а не свіжий з мережі; після збірки він сервісу не потрібен
RUN pip install --no-cache-dir --no-deps --no-build-isolation . && pip uninstall --yes setuptools
ENV DB_PATH=/data/incidents.db PYTHONUNBUFFERED=1
# Сервіс працює не під root, а під окремим uid 10001: злам застосунку не дає root навіть усередині контейнера. Цьому ж uid
# належать /data (новий том incidents бере власника й права звідси), ключ HTTPS (deploy/gen-certs.sh, HTTP_UID) і том
# incidents стенда, піднятого старим образом під root (сервіс data-owner у docker-compose.yml)
RUN groupadd --system --gid 10001 dronewatch \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin dronewatch \
    && install -d -m 0700 -o 10001 -g 10001 /data
USER 10001:10001
EXPOSE 8000
# HTTPS: сертифікат і ключ сервісу задаються TLS_CERT_FILE / TLS_KEY_FILE (див. docker-compose.yml); без них сервіс не стартує
HEALTHCHECK --interval=10s --timeout=3s --start-period=15s CMD ["python", "-m", "dronewatch.service.healthcheck"]
CMD ["python", "-m", "dronewatch.service.serve"]

# Копії бази SQLite (сервіс db-backup у docker-compose.yml, --target backup): той самий код і uid плюс програма age.
# /work тримає незашифровану копію лише на час роботи
FROM service AS backup
USER root
RUN apt-get update && apt-get install -y --no-install-recommends age && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o 10001 -g 10001 /backups /work
COPY docker/sqlite-backup.sh /usr/local/bin/sqlite-backup.sh
RUN chmod 0755 /usr/local/bin/sqlite-backup.sh
USER 10001:10001
HEALTHCHECK NONE
ENTRYPOINT ["/usr/local/bin/sqlite-backup.sh"]
CMD []

# Останній етап = те, що збирається без --target: сервіс
FROM service
