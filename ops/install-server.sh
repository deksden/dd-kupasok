#!/usr/bin/env bash
set -euo pipefail
source_dir=$1
name=dd-kupasok
app=/opt/$name
settings=/etc/$name
unit=/etc/systemd/system/$name.service
fragment=/etc/caddy/$name.Caddyfile
config=/etc/caddy/Caddyfile
import="    import $fragment"

exec 9>/run/lock/dd-kupasok-install.lock
flock -n 9
[[ -f "$config" && ! -L "$config" ]]
for path in "$app" "$settings" "$unit" "$fragment"; do
  [[ ! -e "$path" && ! -L "$path" ]]
done
test -z "$(ss -H -ltn sport = :8795)"
if grep -Fq "$import" "$config"; then exit 1; fi

stage=$(mktemp -d /etc/caddy/.dd-kupasok.XXXXXX)
modified=0
activated=0
done=0
cleanup() {
  local code=$?
  if (( done == 0 && modified == 1 )); then
    if (( activated == 1 )) && cmp -s "$config" "$stage/deployed"; then
      mv -f "$stage/original" "$config"
      systemctl reload caddy || echo 'Caddy rollback reload failed' >&2
    fi
    systemctl disable --now "$name" >/dev/null 2>&1 || true
    rm -f "$unit" "$fragment" "$app/"{kupasok,mobile,classification,alice_import,alice_reminders,shopping_rules,list_sync,agent_tools}.py "$settings/bridge-token" "$settings/settings" "$settings/openrouter"
    rmdir "$app" "$settings" 2>/dev/null || true
    systemctl daemon-reload
  fi
  rm -f "$stage/original" "$stage/candidate" "$stage/deployed"
  rmdir "$stage"
  exit "$code"
}
trap cleanup EXIT
cp -p "$config" "$stage/original"
cp -p "$config" "$stage/candidate"
awk -v new_import="$import" '
  /^:8000 \{/ { in_primary = 1 }
  in_primary && /^    import \/etc\/caddy\/digest-monitor\.Caddyfile$/ { print new_import; found++ }
  { print }
  /^\}/ { in_primary = 0 }
  END { if (found != 1) exit 1 }
' "$stage/original" > "$stage/candidate"
cp -p "$stage/candidate" "$stage/deployed"

mkdir -m 755 "$app"
modified=1
mkdir -m 700 "$settings"
install -m 644 "$source_dir/"{kupasok,mobile,classification,alice_import,alice_reminders,shopping_rules,list_sync,agent_tools}.py "$app/"
install -m 600 "$source_dir/bridge-token" "$settings/bridge-token"
install -m 600 /dev/null "$settings/settings"
if [[ -f "$source_dir/openrouter" ]]; then install -m 600 "$source_dir/openrouter" "$settings/openrouter"; fi
install -m 644 "$source_dir/$name.service" "$unit"
install -m 644 "$source_dir/$name.Caddyfile" "$fragment"
caddy validate --config "$stage/candidate" --adapter caddyfile
systemctl daemon-reload
systemctl enable --now "$name"
curl --silent --show-error --fail --retry 2 --retry-connrefused --max-time 2 \
  -H 'Content-Type: application/json' \
  -d '{"request":{"original_utterance":"ping"},"version":"1.0"}' \
  http://127.0.0.1:8795/kupasok/alice | /usr/bin/python3 -c 'import json,sys; assert json.load(sys.stdin)["response"]["text"] == "pong"'
cmp "$config" "$stage/original"
mv -f "$stage/candidate" "$config"
activated=1
systemctl reload caddy
systemctl is-active "$name" caddy dd-bloggy alice-kupit-demo
done=1
