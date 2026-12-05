# Віддача копій другій машині: sshd під непривілейованим користувачем, один дозволений ключ, лише `rrsync -ro /backups`.
FROM debian:bookworm-slim
# uid 999 = власник файлів копій (postgres в образі dw-backup). Користувача створюємо ДО пакетів, щоб номер не зайняли.
RUN groupadd -g 999 dwexport && useradd -u 999 -g 999 -M -d /nonexistent -s /bin/sh dwexport && usermod -p '*' dwexport \
    && apt-get update \
    && apt-get install -y --no-install-recommends openssh-server rsync python3 \
    && rm -rf /var/lib/apt/lists/* /etc/ssh/ssh_host_* \
    && test -x /usr/bin/rrsync \
    && mkdir -p /run/sshd \
    && install -d -m 0700 -o dwexport -g dwexport /backups /hostkeys
COPY sshd_config /etc/ssh/dw_sshd_config
COPY entrypoint.sh /opt/dw/entrypoint.sh
RUN chmod 0755 /opt/dw/entrypoint.sh
USER dwexport
ENTRYPOINT ["/opt/dw/entrypoint.sh"]
