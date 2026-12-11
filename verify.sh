#!/usr/bin/env bash
# One-command verification: unit/property tests plus the three-part acceptance run.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

python -m unittest discover -s tests -v
python -m chamber_risk.generate --out "$ROOT/data/case"
python -m chamber_risk.accept --case "$ROOT/data/case" --out "$ROOT/reports/acceptance"
python -m chamber_risk.replay --staged --acceptance-out "$ROOT/reports/acceptance" > "$ROOT/reports/replay-staged.txt"

echo
echo "VERIFY OK: $ROOT/reports/acceptance/acceptance_report.json"
