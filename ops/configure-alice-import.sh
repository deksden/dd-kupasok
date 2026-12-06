#!/usr/bin/env bash
set -euo pipefail

service=dd-kupasok
app=/opt/$service
runtime=$app/alice-runtime
settings=/etc/$service
credential=$settings/alice-shopping.json
dropins=/etc/systemd/system/$service.service.d
dropin=$dropins/alice-shopping.conf

exec 9>/run/lock/dd-kupasok-install.lock
flock -n 9

case "${1:-}" in
  prepare)
    stage=$(mktemp -d "$app/.alice-runtime.XXXXXXXX")
    trap 'rm -rf "$stage"' EXIT
    chmod 755 "$stage"
    mkdir "$stage/alice_vendor"
    vendor=https://raw.githubusercontent.com/Gmaranet/YandexStation/7c1be3f73c135681958edde0bde72f64f57c7187/custom_components/yandex_station/core
    for module in yandex_session yandex_dialog; do
      curl -fsS --max-time 30 "$vendor/$module.py" -o "$stage/alice_vendor/$module.py"
    done
    (cd "$stage/alice_vendor"; sha256sum -c <<'SUMS'
6fca94784f47ccc6007f6dcb7bd4d7b64c202f6ca9a77b7f02b68a3d7f8fb4af  yandex_session.py
b042ecafbaae70d2302a2f9437e1f584ed956fdf9a1dc51c931c4ce4cc1c3d62  yandex_dialog.py
SUMS
    )
    if [[ -d "$runtime" ]]; then
      cmp "$stage/alice_vendor/yandex_session.py" "$runtime/alice_vendor/yandex_session.py"
      cmp "$stage/alice_vendor/yandex_dialog.py" "$runtime/alice_vendor/yandex_dialog.py"
      exit
    fi
    uv --no-config --no-cache pip install --python /usr/bin/python3 --target "$stage" 'aiohttp>=3.12,<4'
    PYTHONPATH="$stage" /usr/bin/python3 -c 'import alice_vendor.yandex_dialog'
    mv -T "$stage" "$runtime"
    ;;
  enable)
    test -d "$runtime" && test -f "$app/alice_import.py"
    umask 077
    stage=$(mktemp "$settings/.alice-shopping.XXXXXXXX")
    trap 'rm -f "$stage"' EXIT
    /usr/bin/python3 -c '
import json, sys
data = json.loads(sys.stdin.buffer.read(8193))
assert set(data) == {"x_token", "device_id", "platform"}
assert all(isinstance(value, str) and 0 < len(value) <= 4096 for value in data.values())
json.dump(data, sys.stdout)
' > "$stage"
    mkdir -p -m 755 "$dropins"
    install -m 644 /dev/stdin "$dropin" <<'UNIT'
[Service]
LoadCredential=alice-shopping:/etc/dd-kupasok/alice-shopping.json
Environment=PYTHONPATH=/opt/dd-kupasok/alice-runtime
UNIT
    mv -f "$stage" "$credential"
    systemctl daemon-reload
    systemctl restart "$service"
    systemctl is-active "$service"
    ;;
  *)
    echo 'Usage: configure-alice-import prepare|enable' >&2
    exit 2
    ;;
esac
