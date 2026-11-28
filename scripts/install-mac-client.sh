#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
app="$HOME/Applications/ApolloWarp.app"
bin="$HOME/.local/bin"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

build_app() {
local stage="$1"
mkdir -p "$stage/Contents/MacOS" "$stage/Contents/Resources/bin" "$stage/Contents/Resources/apollo_warp"
install -m 755 "$root/bin/apollo-warp" "$stage/Contents/Resources/bin/apollo-warp"
cp "$root"/apollo_warp/*.py "$root"/apollo_warp/hud.html "$stage/Contents/Resources/apollo_warp/"
local arch
for arch in arm64 x86_64; do
    swiftc -swift-version 5 -O -target "$arch-apple-macosx12.0" "$root/src/ApolloWarpApp.swift" \
        -o "$stage/Contents/ApolloWarp-$arch"
done
lipo -create "$stage/Contents/ApolloWarp-arm64" "$stage/Contents/ApolloWarp-x86_64" \
    -output "$stage/Contents/MacOS/ApolloWarp"
rm -- "$stage/Contents/ApolloWarp-arm64" "$stage/Contents/ApolloWarp-x86_64"
cat > "$stage/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key><string>io.github.yxang.ApolloWarp</string>
    <key>CFBundleName</key><string>ApolloWarp</string>
    <key>CFBundleExecutable</key><string>ApolloWarp</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleVersion</key><string>1</string>
    <key>LSUIElement</key><true/>
    <key>NSAppTransportSecurity</key>
    <dict><key>NSAllowsLocalNetworking</key><true/></dict>
    <key>NSLocalNetworkUsageDescription</key>
    <string>ApolloWarp uses the local network to connect to your streaming hosts and view the secondary display.</string>
</dict>
</plist>
PLIST
plutil -lint "$stage/Contents/Info.plist"
codesign --force --sign - "$stage"
}

if [[ "$(uname -s)" == Darwin && $# -eq 2 && "$1" == --build ]]; then
    build_app "$2"
    exit 0
fi

if [[ "$(uname -s)" != Darwin || $# -ne 0 ]]; then
    echo "Run this script on macOS without arguments." >&2
    exit 2
fi
if ! xcode-select -p >/dev/null 2>&1; then
    echo "Install the Apple command line tools with xcode-select --install, then rerun." >&2
    exit 1
fi
command -v python3 >/dev/null || { echo "Python 3 is required." >&2; exit 1; }
if [[ ! -x /Applications/Moonlight.app/Contents/MacOS/Moonlight &&
      ! -x "$HOME/Applications/Moonlight.app/Contents/MacOS/Moonlight" ]]; then
    command -v brew >/dev/null || { echo "Install Moonlight.app or use brew install --cask moonlight." >&2; exit 1; }
    brew install --cask moonlight
fi

mkdir -p "$HOME/Applications" "$bin"
if [[ -e "$bin/apollo-warp" && ! -L "$bin/apollo-warp" ]]; then
    echo "$bin/apollo-warp already exists and is not a symlink." >&2
    exit 1
fi
stage="$(mktemp -d "$HOME/Applications/.ApolloWarp.XXXXXX")"
trap 'rm -rf -- "$stage"' EXIT
build_app "$stage"
ln -sfn "$root/bin/apollo-warp" "$bin/apollo-warp"
"$bin/apollo-warp" configure-client
# Update the installed bundle in place only after the new build has passed validation.
if [[ -d "$app" ]]; then
    mv -f "$stage/Contents/MacOS/ApolloWarp" "$app/Contents/MacOS/ApolloWarp"
    mv -f "$stage/Contents/Info.plist" "$app/Contents/Info.plist"
    ditto "$stage/Contents/Resources" "$app/Contents/Resources"
    codesign --force --sign - "$app"
else
    mv "$stage" "$app"
fi
open "$app"
