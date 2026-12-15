#!/usr/bin/env bash
# The only shared application state is the transfer directory.
set -euo pipefail
kit=$(realpath "${1:-dist/offline}")
scripts=$(cd "$(dirname "$0")" && pwd)
transfer=$(mktemp -d)
trap 'rm -rf "$transfer"' EXIT
(cd "$kit" && sha256sum -c SHA256SUMS)
for role in sender receiver; do
    docker run --rm --network none --user "$(id -u):$(id -g)" \
        -e HOME=/tmp -e VIRTUDOC_HOME=/tmp/index -w /tmp \
        -v "$kit:/kit:ro" -v "$transfer:/transfer" \
        -v "$scripts/offline-check.py:/check.py:ro" \
        python:3.13-slim sh -ec '
            tar -xzf /kit/*-offline-*.tar.gz
            cd *-offline-*/
            sha256sum -c SHA256SUMS
            python -m venv /tmp/venv
            export PATH="/tmp/venv/bin:$PATH"
            python -m pip install --no-index --find-links=wheels virtudoc
            python -m pip check
            python /check.py "$1"
        ' sh "$role"
done
