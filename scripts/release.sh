#!/usr/bin/env bash
# Build the release files of one git revision: wheel, sdist, single-file zipapp, SHA256SUMS.
# Usage: scripts/release.sh [REF]   (default HEAD; OUT=dist by default)
# Stdlib and setuptools only: no network, no 'build' package. The tree comes from
# 'git archive', so untracked files (runs/, local notes) never reach the release.
# PRIVATE_PATTERNS (optional, egrep, case-insensitive): refuse if a release file matches.
set -euo pipefail
REF=${1:-HEAD}
HERE=$(cd "$(dirname "$0")/.." && pwd)
OUT=$(mkdir -p "${OUT:-$HERE/dist}" && cd "${OUT:-$HERE/dist}" && pwd)
PY=${PYTHON:-python3}
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

git -C "$HERE" archive "$REF" | tar -x -C "$tmp" && mkdir "$tmp/src" && (cd "$tmp" && find . -mindepth 1 -maxdepth 1 ! -name src -exec mv {} src/ \;)
VERSION=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$tmp/src/payg2mls/__init__.py")
[ -n "$VERSION" ] || { echo "no __version__ in payg2mls/__init__.py" >&2; exit 1; }
export SOURCE_DATE_EPOCH=$(git -C "$HERE" log -1 --format=%ct "$REF")
rm -f "$OUT"/payg2mls-"$VERSION"* "$OUT/SHA256SUMS"

(cd "$tmp/src" && "$PY" -c "
from setuptools import build_meta as b
names = [b.build_sdist('$OUT'), b.build_wheel('$OUT')]
open('$tmp/names', 'w').write(chr(10).join(names))") >"$tmp/build.log" 2>&1 || { cat "$tmp/build.log" >&2; exit 1; }
sed 's/^/built /' "$tmp/names"; echo

# zipapp: the package only, no tests; runs with any python3 >= 3.9, without pip
mkdir "$tmp/app" && cp -r "$tmp/src/payg2mls" "$tmp/app/"
find "$tmp/app" -name __pycache__ -prune -exec rm -rf {} +
"$PY" -m zipapp "$tmp/app" -m payg2mls.cli:main -p "/usr/bin/env python3" -c -o "$OUT/payg2mls-$VERSION.pyz"
echo "built payg2mls-$VERSION.pyz"

if [ -n "${PRIVATE_PATTERNS:-}" ]; then
    for f in "$OUT"/payg2mls-"$VERSION"*; do
        if { case "$f" in *.tar.gz) tar -xzOf "$f";; *) unzip -p "$f";; esac; } | grep -aqiE "$PRIVATE_PATTERNS"; then
            echo "REFUSED: $(basename "$f") matches PRIVATE_PATTERNS" >&2; exit 1
        fi
    done
    echo "private patterns: none found"
fi
(cd "$OUT" && sha256sum payg2mls-"$VERSION"* > SHA256SUMS && cat SHA256SUMS)
