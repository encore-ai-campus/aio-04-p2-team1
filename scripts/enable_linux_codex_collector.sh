#!/usr/bin/env bash
set -euo pipefail

codex_path="$HOME/.local/bin/codex"
if [[ ! -x "$codex_path" ]]; then
  codex_path=$(command -v codex || true)
fi
if [[ -z "$codex_path" || "$codex_path" == /mnt/* ]]; then
  echo "Install the Linux Codex CLI inside WSL before enabling this collector." >&2
  exit 2
fi

install_dir="$HOME/.local/share/agentcenter-demo"
config_dir="$HOME/.config/agentcenter"
unit_dir="$HOME/.config/systemd/user"
if [[ ! -f "$config_dir/collector.env" || ! -f "$install_dir/connector/codex_collector.py" ]]; then
  echo "Install the Linux demo collector first." >&2
  exit 2
fi

mkdir -p "$unit_dir"
cat > "$unit_dir/agentcenter-demo-codex.service" <<EOF
[Unit]
Description=Agent Center Linux Codex collector
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$install_dir
EnvironmentFile=$config_dir/collector.env
ExecStart=/usr/bin/python3 -m connector.codex_collector
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now agentcenter-demo-codex.service
echo "Service: agentcenter-demo-codex.service"
