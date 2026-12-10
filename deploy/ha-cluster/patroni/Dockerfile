# PostgreSQL 16 під керуванням Patroni (лідерство в etcd). Spilo не береться: він важкий і заточений під AWS/Kubernetes.
# Збирати на кожному вузлі даних (A і B): docker compose -f docker-compose.node.yml build postgres
FROM postgres:19
# Зафіксовані версії з хешами (requirements.txt). Спершу збірник: python-etcd приходить без колеса
COPY requirements-build.txt requirements.txt /tmp/
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-pip python3-venv gettext-base ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir --require-hashes -r /tmp/requirements-build.txt \
    && /opt/patroni/bin/pip install --no-cache-dir --require-hashes --no-build-isolation -r /tmp/requirements.txt \
    && /opt/patroni/bin/pip uninstall --yes setuptools \
    && rm /tmp/requirements-build.txt /tmp/requirements.txt
COPY entrypoint.sh patroni.yml.tmpl post_bootstrap.sh /opt/dw/
RUN chmod 0755 /opt/dw/entrypoint.sh /opt/dw/post_bootstrap.sh
ENTRYPOINT ["/opt/dw/entrypoint.sh"]
