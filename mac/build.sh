#!/bin/bash
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
local_dir="$repo/.local"
destination="$local_dir/Купасок.app"
mkdir -m 700 -p "$local_dir"
stage=$(mktemp -d "$local_dir/build.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
bundle="$stage/Купасок.app"
iconset="$stage/Kupasok.iconset"
art="$repo/assets/Kupasok.xcassets/AppIcon.appiconset/Kupasok.png"
mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources" "$iconset"
cp "$repo/mac/Info.plist" "$bundle/Contents/Info.plist"
for size in 16 32 128 256 512; do
  /usr/bin/sips -z "$size" "$size" "$art" --out "$iconset/icon_${size}x${size}.png" >/dev/null
  /usr/bin/sips -z "$((size * 2))" "$((size * 2))" "$art" \
    --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
/usr/bin/iconutil -c icns "$iconset" -o "$bundle/Contents/Resources/Kupasok.icns"
/usr/bin/clang -fobjc-arc -O2 -mmacosx-version-min=14.0 \
  -c "$repo/mac/ReminderSections.m" -o "$stage/ReminderSections.o"
/usr/bin/swiftc -swift-version 5 -target "$(uname -m)-apple-macosx14.0" -parse-as-library -O \
  -import-objc-header "$repo/mac/ReminderSections.h" "$stage/ReminderSections.o" \
  "$repo/mac/"*.swift "$repo/shared/swift/"*.swift \
  -o "$bundle/Contents/MacOS/KupasokBridge"
/usr/bin/codesign --force --sign "${KUPASOK_SIGN_IDENTITY:--}" "$bundle"
/usr/bin/codesign --verify "$bundle"
if [[ -e "$destination" ]]; then mv "$destination" "$stage/previous.app"; fi
if ! mv "$bundle" "$destination"; then
  if [[ -d "$stage/previous.app" ]]; then mv "$stage/previous.app" "$destination"; fi
  exit 1
fi
printf '%s\n' "$destination"
