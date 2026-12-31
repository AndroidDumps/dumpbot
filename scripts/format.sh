#!/usr/bin/env bash
set -ex

# If an argument or $path was given then format only that file, else format entire dumpyarabot
path="${1:-${path:-dumpyarabot}}"

# Format
autoflake --remove-all-unused-imports --recursive --remove-unused-variables --in-place ${path} --exclude=__init__.py
black ${path}
isort ${path}
