#!/bin/sh
set -eu
umask 077

action=${1:-install}
source_dir=$(CDPATH='' cd "$(dirname "$0")" && pwd)
if [ "$#" -gt 0 ]; then shift; fi

if [ "$action" = install ]; then
    [ "$(id -u)" = 0 ] || { echo "Run as root on OpenWrt" >&2; exit 1; }
    [ -d /www/luci-static/resources/view ] || {
        echo "Install LuCI first" >&2
        exit 1
    }
    if ! /usr/bin/env python3 -c 'import ssl, fcntl, secrets, urllib.request, concurrent.futures' 2>/dev/null; then
        if command -v apk >/dev/null; then
            apk add python3 ca-bundle
        else
            opkg update
            opkg install python3 ca-bundle
        fi
    fi
    /usr/bin/env python3 -c 'import ssl, fcntl, secrets, urllib.request, concurrent.futures'
    if [ "${1:-}" = --github ]; then
        shift
        tmp=$(mktemp -d)
        trap 'rm -rf "$tmp"' EXIT
        ref=${PODKOP_REF:-main}
        case "$ref" in
            main) path=heads/main ;;
            v[0-9]*)
                printf '%s\n' "$ref" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$' || exit 1
                path=tags/$ref
                ;;
            *) echo "Expected main or a version tag" >&2; exit 1 ;;
        esac
        wget -O "$tmp/source.tar.gz" "https://codeload.github.com/Gizex/podkop-blanc-sync/tar.gz/refs/$path"
        tar -xzf "$tmp/source.tar.gz" -C "$tmp"
        for source_dir in "$tmp"/podkop-blanc-sync-*; do
            [ -f "$source_dir/scripts/manage.py" ] && break
        done
        [ -f "$source_dir/scripts/manage.py" ] || {
            echo "Installer not found in source archive" >&2
            exit 1
        }
        if [ "$ref" != main ] && [ -f "$source_dir/VERSION" ]; then
            printf '%s\n' "$ref" > "$source_dir/VERSION"
        fi
    fi
fi

if [ -f "$source_dir/scripts/manage.py" ]; then
    manager="$source_dir/scripts/manage.py"
else
    manager="$source_dir/manage.py"
fi
python3 -B "$manager" "$action" "$@"
