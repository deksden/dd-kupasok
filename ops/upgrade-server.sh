#!/usr/bin/env bash
set -euo pipefail
source_dir=$1
service=dd-kupasok
app=/opt/$service
unit=/etc/systemd/system/$service.service
fragment=/etc/caddy/$service.Caddyfile
settings=/etc/$service/openrouter
database=/var/lib/$service/kupasok.sqlite3

exec 9>/run/lock/dd-kupasok-install.lock
flock -n 9
test -f "$app/kupasok.py" && test -f "$unit" && test -f "$fragment" && test -f "$database"
backup=$(mktemp -d "/var/backups/$service.XXXXXXXX")
chmod 700 "$backup"
sqlite3 "$database" ".backup '$backup/kupasok.sqlite3'"
files=("$app/kupasok.py" "$app/mobile.py" "$app/classification.py" "$app/alice_import.py" "$app/alice_reminders.py" "$app/shopping_rules.py" "$app/list_sync.py" "$app/agent_tools.py" "$unit" "$fragment" "$settings")
for file in "${files[@]}"; do
  if [[ -f "$file" ]]; then cp -p "$file" "$backup/$(basename "$file")"; fi
done

rollback() {
  local result=$?
  trap - EXIT
  if (( result != 0 )); then
    for file in "${files[@]}"; do
      local saved="$backup/$(basename "$file")"
      if [[ -f "$saved" ]]; then
        cp -p "$saved" "$file"
      else
        rm -f "$file"
      fi
    done
    systemctl daemon-reload
    systemctl restart "$service" || true
    systemctl reload caddy || true
  fi
  printf 'Backup: %s\n' "$backup"
  exit "$result"
}
trap rollback EXIT

install -m 644 "$source_dir/"{kupasok,mobile,classification,alice_import,alice_reminders,shopping_rules,list_sync,agent_tools}.py "$app/"
install -m 644 "$source_dir/$service.service" "$unit"
install -m 644 "$source_dir/$service.Caddyfile" "$fragment"
if [[ -f "$source_dir/openrouter" ]]; then install -m 600 "$source_dir/openrouter" "$settings"; fi
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl daemon-reload
systemctl restart "$service"
curl --silent --show-error --fail --retry 3 --retry-connrefused --max-time 3 \
  -H 'Content-Type: application/json' \
  -d '{"request":{"original_utterance":"ping"},"version":"1.0"}' \
  http://127.0.0.1:8795/kupasok/alice | python3 -c 'import json,sys; assert json.load(sys.stdin)["response"]["text"] == "pong"'
systemctl reload caddy
systemctl is-active "$service" caddy dd-bloggy
