#!/usr/bin/env bash
# All checks for this repo: actionlint on every template, then the behaviour tests.
# Needs uv, and either actionlint on PATH or Go (to run the pinned version).
set -euo pipefail
cd "$(dirname "$0")/.."

ACTIONLINT_VERSION=v1.7.12
echo "== actionlint"
if command -v actionlint >/dev/null; then
  actionlint
elif command -v go >/dev/null; then
  go run "github.com/rhysd/actionlint/cmd/actionlint@$ACTIONLINT_VERSION"
else
  echo "actionlint not found: install it, or install Go" >&2
  exit 1
fi

echo "== template tests"
uv run --no-project --with pyyaml==6.0.3 python -m unittest discover -s tests -v
