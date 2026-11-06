#!/usr/bin/env bash
# Install only the reviewed runtime. Model caching/inference are separate steps.
set -euo pipefail

archive=/var/cache/llmregression/ollama-linux-amd64-0.40.5.tar.zst
checksum=dc5eabc292f9949546c90a97c820f924b035e05243b0de13c7f366182562169c
prefix=/opt/llmreg-ollama/0.40.5
unit=/etc/systemd/system/llmreg-ollama.service

printf "%s  %s\n" "$checksum" "$archive" | sudo sha256sum --check
if sudo test -e "$unit" || sudo test -e "$prefix"; then
  printf "Installation already exists; inspect it before changing it.\n" >&2
  exit 1
fi
if [ -n "$(ss -H -lnt 'sport = :11434')" ]; then
  printf "Port11434 is occupied; the existing process was left unchanged.\n" >&2
  exit 1
fi

sudo install -d -m0755 "$prefix"
sudo tar --zstd --extract --file="$archive" --directory="$prefix" \
  --no-same-owner --no-same-permissions
sudo test -x "$prefix/bin/ollama"

if ! id -u llmreg-ollama >/dev/null 2>&1; then
  sudo useradd --system --user-group --create-home \
    --home-dir /var/lib/llmreg-ollama --shell /usr/sbin/nologin llmreg-ollama
fi
test "$(id -u llmreg-ollama)" -ne 0
sudo install -d -o llmreg-ollama -g llmreg-ollama -m0755 /var/lib/llmreg-ollama
sudo install -d -o llmreg-ollama -g llmreg-ollama -m0750 /var/lib/llmreg-ollama/models

sudo tee "$unit" >/dev/null <<'UNIT'
[Unit]
Description=LLMRegression pinned local Ollama
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=exec
User=llmreg-ollama
Group=llmreg-ollama
ExecStart=/opt/llmreg-ollama/0.40.5/bin/ollama serve
Environment="HOME=/var/lib/llmreg-ollama"
Environment="OLLAMA_HOST=127.0.0.1:11434"
Environment="OLLAMA_MODELS=/var/lib/llmreg-ollama/models"
Environment="OLLAMA_NO_CLOUD=1"
Environment="OLLAMA_MAX_LOADED_MODELS=1"
Environment="OLLAMA_NUM_PARALLEL=1"
Environment="OLLAMA_CONTEXT_LENGTH=8192"
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
UMask=0027
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/llmreg-ollama

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now llmreg-ollama.service
sudo systemctl is-active llmreg-ollama.service

# Bounded read-only readiness polling, never generation or a model-call retry.
curl --fail --silent --show-error --noproxy '*' \
  --retry 5 --retry-connrefused --retry-delay 1 --retry-max-time 15 \
  --connect-timeout 2 --max-time 3 http://127.0.0.1:11434/api/version |
  python3 -c 'import json,sys; version=json.load(sys.stdin).get("version"); print("Actual runtime:",version); sys.exit(0 if version=="0.40.5" else 2)'

ss -lnt 'sport = :11434'
sha256sum "$prefix/bin/ollama"
