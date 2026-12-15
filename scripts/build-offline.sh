#!/usr/bin/env bash
# Run from the repository root on the same platform as the offline target.
set -euo pipefail

output=${1:-dist/offline}
mkdir -p "$output"
output=$(cd "$output" && pwd)
if [[ -n $(ls -A "$output") ]]; then
    echo "Choose an empty output directory to avoid mixing builds." >&2
    exit 1
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
version=$(python -c 'from virtudoc import __version__; print(__version__)')
platform=$(python -c 'import sys, sysconfig; print(f"{sysconfig.get_platform()}-py{sys.version_info.major}.{sys.version_info.minor}")')
name="virtudoc-$version-offline-$platform"

python -m build --outdir "$output"
mkdir -p "$work/$name/wheels"
python -m pip download --only-binary=:all: --dest "$work/$name/wheels" "$output"/virtudoc-*.whl
(
    cd "$work/$name"
    sha256sum wheels/*.whl > SHA256SUMS
    cat > INSTALL.txt <<'END'
Use the same OS, architecture, Python minor version and compatible system
libraries as the build host. From this directory, verify and install with

sha256sum -c SHA256SUMS
python -m venv .venv
.venv/bin/python -m pip install --no-index --find-links=wheels virtudoc
.venv/bin/python -m pip check
.venv/bin/virtudoc --help
END
)
tar -C "$work" -czf "$output/$name.tar.gz" "$name"
(
    cd "$output"
    sha256sum ./*.whl ./*.tar.gz > SHA256SUMS
)
