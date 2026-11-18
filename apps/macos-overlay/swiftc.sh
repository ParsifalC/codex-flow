#!/usr/bin/env bash
set -euo pipefail

has_swiftui_macro_plugin() {
    [[ -n "${1:-}" && -f "$1/Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins/libSwiftUIMacros.dylib" ]]
}

developer_dir="${DEVELOPER_DIR:-}"
if [[ -n "$developer_dir" && "$developer_dir" == *.app ]]; then
    developer_dir="$developer_dir/Contents/Developer"
fi

if [[ -z "$developer_dir" ]]; then
    developer_dir="$(xcode-select -p 2>/dev/null || true)"
fi

if ! has_swiftui_macro_plugin "$developer_dir"; then
    developer_dir=""
    shopt -s nullglob
    for candidate in /Applications/Xcode*.app/Contents/Developer "$HOME"/Applications/Xcode*.app/Contents/Developer; do
        if has_swiftui_macro_plugin "$candidate"; then
            developer_dir="$candidate"
            break
        fi
    done
    shopt -u nullglob
fi

if [[ -n "$developer_dir" ]]; then
    swiftui_plugin_dir="$developer_dir/Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins"
    exec env "DEVELOPER_DIR=$developer_dir" xcrun swiftc -plugin-path "$swiftui_plugin_dir" "$@"
fi

exec swiftc "$@"
