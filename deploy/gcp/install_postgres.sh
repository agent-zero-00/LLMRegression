#!/usr/bin/env bash
# First installation of PostgreSQL18 from its signed official Ubuntu repository.
set -euo pipefail

. /etc/os-release
test "$ID" = ubuntu
test "$VERSION_CODENAME" = noble
test "$(dpkg --print-architecture)" = amd64
if sudo test -e /etc/apt/sources.list.d/pgdg.sources; then
  printf "PGDG configuration already exists; inspect it before changing it.\n" >&2
  exit 1
fi

key="$HOME/pgdg.asc"
if ! test -f "$key"; then
  curl -4 --fail --location --silent --show-error --noproxy '*' \
    --proto '=https' --proto-redir '=https' --connect-timeout 15 --max-time 60 \
    --output "$key" https://apt.postgresql.org/pub/repos/apt/ACCC4CF8.asc
fi
fingerprint=$(gpg --batch --show-keys --with-colons "$key" |
  awk -F: '$1=="fpr" && !seen {print $10; seen=1}')
test "$fingerprint" = B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8
printf "Verified PostgreSQL repository key: %s\n" "$fingerprint"

sudo install -d -m0755 /usr/share/postgresql-common/pgdg
sudo install -m0644 "$key" /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc
sudo tee /etc/apt/sources.list.d/pgdg.sources >/dev/null <<'PGDG'
Types: deb
URIs: https://apt.postgresql.org/pub/repos/apt
Suites: noble-pgdg
Architectures: amd64
Components: main
Signed-By: /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc
PGDG

sudo apt-get -o Acquire::ForceIPv4=true update
sudo env DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::ForceIPv4=true install -y --no-install-recommends \
  postgresql-18 postgresql-client-18
pg_lsclusters
(
  cd /tmp
  sudo -u postgres psql --cluster 18/main -X --set=ON_ERROR_STOP=1 \
    --dbname=postgres --command='SELECT version(); SHOW listen_addresses; SHOW port;'
)
