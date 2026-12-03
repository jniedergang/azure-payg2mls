#!/usr/bin/env bash
# Build the release files, then install and run them in containers WITHOUT network
# (podman --network none): the offline installation the release promises.
# Usage: tests/test_release.sh [REF]   IMAGES="..." to choose the Python images.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
IMAGES=${IMAGES:-"docker.io/library/python:3.9-slim registry.suse.com/bci/python:3.12"}
out=$(mktemp -d); trap 'rm -rf "$out"' EXIT
OUT="$out" "$HERE/scripts/release.sh" "${1:-HEAD}" >/dev/null
VERSION=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$HERE/payg2mls/__init__.py")
fail=0
for img in $IMAGES; do
    if podman run --rm --network none -v "$out:/dist:ro,Z" -e V="$VERSION" "$img" sh -ec '
        cd /dist && sha256sum -c --quiet SHA256SUMS
        ! python3 -c "import urllib.request as u; u.urlopen(\"https://pypi.org\", timeout=3)" 2>/dev/null
        python3 -m venv /tmp/v && /tmp/v/bin/pip install -q --no-index --no-deps /dist/payg2mls-$V-py3-none-any.whl
        [ "$(/tmp/v/bin/payg2mls --version)" = "payg2mls $V" ]
        [ "$(python3 /dist/payg2mls-$V.pyz --version)" = "payg2mls $V" ]
        PYTHONPATH=/dist/payg2mls-$V.pyz python3 -c "
import pkgutil
from payg2mls import inventory
assert inventory.collect_script().startswith(\"#!\")
assert b\"<html\" in pkgutil.get_data(\"payg2mls.ui\", \"index.html\").lower()"
        set +e; python3 /dist/payg2mls-$V.pyz doctor --non-interactive >/tmp/d 2>&1; rc=$?; set -e
        [ $rc -eq 1 ] && grep -q "Azure CLI" /tmp/d
        tar -tzf /dist/payg2mls-$V.tar.gz | grep -q "payg2mls-$V/payg2mls/inventory/collect.sh"
    '; then echo "PASS $img"; else echo "FAIL $img"; fail=1; fi
done
exit $fail
