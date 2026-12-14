#!/usr/bin/env bash
set -euo pipefail

base_url=${1:-}
enrollment_file=${2:-}
consent=${3:-}
if [[ -z "$base_url" || -z "$enrollment_file" ]]; then
  echo "usage: install_linux_demo.sh BASE_URL ENROLLMENT_TOKEN_FILE [--accept-local-read]" >&2
  exit 2
fi
if [[ "$base_url" != https://* && "$base_url" != http://172.* && "$base_url" != http://127.0.0.1:* ]]; then
  echo "Use HTTPS or a local demo network address." >&2
  exit 2
fi
if [[ "$consent" != --accept-local-read ]]; then
  read -r -p "Allow reading local agent session metadata and host metrics? [y/N] " reply
  if [[ "$reply" != y ]]; then
    echo "Local collection was declined." >&2
    exit 3
  fi
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
install_dir="$HOME/.local/share/agentcenter-demo"
config_dir="$HOME/.config/agentcenter"
unit_dir="$HOME/.config/systemd/user"
mkdir -p "$install_dir/connector/adapters" "$config_dir" "$unit_dir"
cp "$source_dir"/connector/*.py "$install_dir/connector/"
cp "$source_dir"/connector/adapters/*.py "$install_dir/connector/adapters/"

python3 - "$base_url" "$enrollment_file" "$config_dir/collector.env" <<'PY'
import json
import os
import pathlib
import sys
import urllib.request

base_url, token_path, config_path = sys.argv[1:]
token = pathlib.Path(token_path).read_text(encoding="utf-8").strip()
request = urllib.request.Request(
    base_url.rstrip("/") + "/api/v1/connectors/enroll",
    data=json.dumps({"token": token}).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(request, timeout=10) as response:
    credential = json.load(response)["credential"]
content = (
    f"AGENTCENTER_BASE_URL={base_url.rstrip('/')}\n"
    f"AGENTCENTER_CONNECTOR_TOKEN={credential}\n"
    "AGENTCENTER_LOCAL_NOTIFY=off\n"
    "AGENTCENTER_LOCAL_ACTIVITY=off\n"
)
flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
descriptor = os.open(config_path, flags, 0o600)
with os.fdopen(descriptor, "w", encoding="utf-8") as config:
    config.write(content)
os.chmod(config_path, 0o600)
PY

unit="$unit_dir/agentcenter-demo-collector.service"
cat > "$unit" <<EOF
[Unit]
Description=Agent Center Linux demo collector
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$install_dir
EnvironmentFile=$config_dir/collector.env
ExecStart=/usr/bin/python3 -m connector.local_agent_collector
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now agentcenter-demo-collector.service
echo "Installed: $install_dir"
echo "Service: agentcenter-demo-collector.service"
if [[ -x "$HOME/.local/bin/codex" ]]; then
  bash "$source_dir/scripts/enable_linux_codex_collector.sh"
else
  echo "Install the Linux Codex CLI to enable model and token collection."
fi
