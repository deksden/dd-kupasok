#!/usr/bin/env bash
set -euo pipefail
source_dir=$1
app=/opt/dd-kupasok
settings=/etc/dd-kupasok
core_dropin=/etc/systemd/system/dd-kupasok.service.d/agent-mcp.conf

exec 9>/run/lock/dd-kupasok-install.lock
flock -n 9
test -f "$app/agent_tools.py"
if [[ ! -f "$settings/agent-token" ]]; then
  test -s "$source_dir/agent-token"
  install -m 600 "$source_dir/agent-token" "$settings/agent-token"
fi
if [[ ! -x "$app/mcp-venv/bin/python" ]]; then
  uv venv --python /usr/bin/python3 "$app/mcp-venv"
fi
uv pip install --python "$app/mcp-venv/bin/python" -r "$source_dir/requirements-mcp.txt"
install -m 644 "$source_dir/"{agent_mcp,agent_oauth,agent_web,delivery_web}.py "$source_dir/agents.css" "$app/"
install -m 644 "$source_dir/dd-kupasok-mcp.service" /etc/systemd/system/
changed=0
if [[ ! -f "$core_dropin" ]]; then
  install -d -m 755 "$(dirname "$core_dropin")"
  install -m 644 /dev/stdin "$core_dropin" <<'DROPIN'
[Service]
LoadCredential=agent-token:/etc/dd-kupasok/agent-token
DROPIN
  changed=1
fi
systemctl daemon-reload
if (( changed )); then systemctl restart dd-kupasok; fi
systemctl enable dd-kupasok-mcp
systemctl restart dd-kupasok-mcp

status=$(curl --silent --show-error --retry 3 --retry-connrefused --max-time 3 --output /dev/null \
  --write-out '%{http_code}' -X POST http://127.0.0.1:8797/kupasok/mcp)
test "$status" = 401
systemctl is-active dd-kupasok dd-kupasok-mcp
