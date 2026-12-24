#!/bin/bash
# Runs inside the built image (action.yml), the repository mounted read-only at
# /work. The tests run on a copy: nothing they or pip write reaches the
# directory the image is built from.
set -euo pipefail
cp -r /work /tmp/checkout
cd /tmp/checkout
# The workflow's value, not the tests'.
unset IMAGE_VERSION
ffmpeg -version | head -n 1
ffprobe -version | head -n 1
packager --version
mkvextract --version
pip install -e '.[dev]'
pip install 'jsonschema[format-nongpl]==4.26.0' 'referencing==0.37.0'
python -m compileall src
ruff check src
ZAENTRUM_SCHEMAS=/tmp/checkout/.schemas pytest -rs
