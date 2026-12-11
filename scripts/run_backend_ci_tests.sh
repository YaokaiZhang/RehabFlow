#!/usr/bin/env bash
# Runs every backend/scripts/test_*.py. They need no model API keys, Qdrant
# server or network, only a migrated PostgreSQL (DATABASE_URL etc.) and the
# exercise catalog (EXERCISE_CATALOG_PATH). See .github/workflows/ci.yml.
set -euo pipefail

cd "$(dirname "$0")/../backend"
export PYTHONPATH=.

shopt -s nullglob
tests=()
for path in scripts/test_*.py; do
  name=${path#scripts/}
  tests+=("${name%.py}")
done
((${#tests[@]})) || { echo "no backend tests found" >&2; exit 1; }

failed=()
for name in "${tests[@]}"; do
  echo "::group::${name}"
  if python "scripts/${name}.py"; then
    echo "::endgroup::"
  else
    echo "::endgroup::"
    echo "::error::${name} failed"
    failed+=("$name")
  fi
done

if ((${#failed[@]})); then
  printf 'Failed: %s\n' "${failed[@]}" >&2
  exit 1
fi
printf 'All %d backend tests passed\n' "${#tests[@]}"
