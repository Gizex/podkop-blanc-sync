#!/bin/sh
# Run with the path to an extracted official OpenWrt SDK.
set -eu
sdk=$(cd "${1:?Usage: scripts/build-package.sh SDK_DIR}" && pwd)
cd "$(dirname "$0")/.."
package=luci-app-podkop-subscriptions
target="$sdk/package/$package"
test -f "$sdk/include/package.mk"
mkdir -p "$target"
cp "packages/$package/Makefile" "$target/"
python3 -B scripts/manage.py stage --dest "$target/files"
make -C "$sdk" defconfig
make -C "$sdk" "package/$package/clean"
make -C "$sdk" "package/$package/compile" V=s
find "$sdk/bin/packages" -name "$package*.ipk" -o -name "$package*.apk"
