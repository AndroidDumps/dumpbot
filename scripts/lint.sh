#!/usr/bin/env bash

set -ex

# If an argument or $path was given then lint only that file, else lint entire dumpyarabot
path="${1:-${path:-dumpyarabot}}"

# Lint
mypy $path
black $path --check
isort --check-only $path
ruff $path
