#!/bin/sh
# Run from any directory, including a newly extracted source archive.
set -eu
umask 077
root=$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd)
exec python3 -I -S -X utf8 "$root/bootstrap.py" "$@"
