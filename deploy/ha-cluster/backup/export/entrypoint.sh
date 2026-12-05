#!/bin/sh
# PULL_PUBLIC_KEY: відкритий ключ другої машини (один рядок ssh-ed25519). Ключ самої цієї машини зберігається в томі /hostkeys;
# рядок для known_hosts друкується в лог і лежить у /hostkeys/known_hosts.line.
set -eu

fail() { echo "export: $*" >&2; exit 2; }
key="${PULL_PUBLIC_KEY:-}"
[ -n "$key" ] || fail "PULL_PUBLIC_KEY не задано"
[ "$(printf '%s\n' "$key" | wc -l)" -eq 1 ] || fail "PULL_PUBLIC_KEY має бути одним рядком"
printf '%s\n' "$key" | grep -Eq '^ssh-ed25519 [A-Za-z0-9+/]+=*( [A-Za-z0-9_.@-]+)?$' || fail "PULL_PUBLIC_KEY: потрібен відкритий ключ ssh-ed25519"

[ -f /hostkeys/ssh_host_ed25519_key ] || ssh-keygen -q -t ed25519 -N '' -C dw-export -f /hostkeys/ssh_host_ed25519_key
awk '{print "[АДРЕСА]:ПОРТ " $1 " " $2}' /hostkeys/ssh_host_ed25519_key.pub > /hostkeys/known_hosts.line
echo "export: рядок для known_hosts другої машини (підставте адресу й порт):"
cat /hostkeys/known_hosts.line

umask 077
printf 'restrict,command="/usr/bin/rrsync -ro /backups" %s\n' "$key" > /tmp/authorized_keys
exec /usr/sbin/sshd -D -e -f /etc/ssh/dw_sshd_config
