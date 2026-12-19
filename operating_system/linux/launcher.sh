#!/bin/sh
# Run in place from an archive, or follow the per-user store's atomic selection.
set -eu
case "$0" in */*) directory=${0%/*} ;; *) directory=. ;; esac
here=$(CDPATH='' cd -P -- "${directory:-/}" && pwd -P)
if [ -f "$here/zero.store" ]; then
    IFS= read -r base <"$here/zero.store"
    case "$base" in /*) ;; *) base=$here/$base ;; esac
    IFS= read -r pointer <"$base/current.json"
    version=${pointer#'{"current":"versions/'}
    version=${version%%'"'*}
    case "$version" in ''|.*|*..*|*[!0-9.]*) echo 'Invalid ZERO engine pointer' >&2; exit 1 ;; esac
    engine=$base/versions/$version
else
    engine=$here/..
fi
export ZERO_LAUNCHER="$here/zero"
if [ "${1-}" = status ] && [ -x "$engine/bin/status" ]; then
    result=0
    "$engine/bin/status" "$engine/zero" "$@" || result=$?
    if [ "$result" != 1 ]; then exit "$result"; fi
fi
exec "$engine/python/bin/python3" -I -B -X utf8 "$engine/zero/apps/cli/main.py" "$@"
