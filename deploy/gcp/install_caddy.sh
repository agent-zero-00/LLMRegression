#!/usr/bin/env bash
# First install only. Keep Caddy masked until reviewed TLS/auth configuration.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  printf 'Run this installer through sudo on the prepared Linux host.\n' >&2
  exit 1
fi
. /etc/os-release
test "$ID" = ubuntu
test "$VERSION_CODENAME" = noble
test "$(dpkg --print-architecture)" = amd64

if command -v caddy >/dev/null 2>&1; then
  printf 'Caddy already exists. Inspect the existing installation first.\n' >&2
  exit 1
fi

keyring=/usr/share/keyrings/caddy-stable-archive-keyring.gpg
source_file=/etc/apt/sources.list.d/caddy-stable.list
cache=/var/cache/llmregression/caddy-bootstrap
for target in "$keyring" "$source_file" "$cache" \
  /etc/caddy /usr/lib/systemd/system/caddy.service \
  /etc/systemd/system/caddy.service /etc/systemd/system/caddy-api.service
do
  if test -e "$target" || test -L "$target"; then
    printf 'Existing bootstrap path requires inspection: %s\n' "$target" >&2
    exit 1
  fi
done
listeners=$(ss -ltnH '( sport = :80 or sport = :443 )')
if test -n "$listeners"; then
  printf 'A web listener already exists; no process was stopped.\n' >&2
  exit 1
fi

install -d -m0755 "$cache"
curl -4 --fail --location --show-error \
  --proto '=https' --proto-redir '=https' \
  --connect-timeout 20 --max-time 120 \
  --output "$cache/caddy-stable.asc" \
  https://dl.cloudsmith.io/public/caddy/stable/gpg.key

fingerprint=$(gpg --batch --show-keys --with-colons "$cache/caddy-stable.asc" |
  awk -F: '$1=="fpr" && !seen {print $10; seen=1}')
test "$fingerprint" = 65760C51EDEA2017CEA2CA15155B6D79CA56EA34
test "$(gpg --batch --show-keys --with-colons "$cache/caddy-stable.asc" | awk -F: '$1=="pub"{n++} END{print n+0}')" = 1
printf 'Verified Caddy repository key: %s\n' "$fingerprint"

gpg --batch --dearmor --output "$cache/caddy-stable.gpg" "$cache/caddy-stable.asc"
install -o root -g root -m0644 "$cache/caddy-stable.gpg" "$keyring"
printf '%s\n' \
  'deb [arch=amd64 signed-by=/usr/share/keyrings/caddy-stable-archive-keyring.gpg] https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version main' \
  > "$source_file"
chmod 0644 "$source_file"

# Official packages auto-start Caddy. Mask both packaged units first, keeping
# the default public web server/API from starting before authentication is ready.
systemctl mask caddy.service caddy-api.service
apt-get -o Acquire::ForceIPv4=true update
candidate=$(apt-cache policy caddy | awk '$1=="Candidate:" {print $2}')
test -n "$candidate"
test "$candidate" != '(none)'
dpkg --compare-versions "$candidate" ge 2.8.0
printf 'Installing signed stable package candidate: %s\n' "$candidate"
apt-cache policy caddy
env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l \
  apt-get -o Acquire::ForceIPv4=true install -y --no-install-recommends "caddy=$candidate"

test "$(systemctl is-enabled caddy.service 2>/dev/null || true)" = masked
test "$(systemctl is-enabled caddy-api.service 2>/dev/null || true)" = masked
if systemctl is-active --quiet caddy.service || systemctl is-active --quiet caddy-api.service; then
  printf 'Unexpected active Caddy unit; inspect before continuing.\n' >&2
  exit 1
fi
listeners=$(ss -ltnH '( sport = :80 or sport = :443 )')
if test -n "$listeners"; then
  printf 'Unexpected web listener after package installation.\n' >&2
  exit 1
fi
systemctl is-active --quiet llmreg-dashboard.service
systemctl is-active --quiet llmreg-ollama.service
systemctl is-active --quiet postgresql@18-main.service

caddy version
dpkg-query -W caddy
sha256sum /usr/bin/caddy
printf 'Caddy installed; both units remain masked/inactive. No TLS/auth configuration or firewall changes made.\n'
printf 'Existing dashboard, Ollama and PostgreSQL services are active. Model requests: 0.\n'
