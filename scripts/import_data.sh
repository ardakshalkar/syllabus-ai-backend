#!/usr/bin/env sh
# After a deploy: the rubric, programs, passports and study plans, in one go (safe to run again).
#   ./scripts/import_data.sh
# Run from syllabus-ai-backend/ after `docker compose up -d`. Needs the server to reach narxoz.edu.kz.
#
#   1. the University's Schools, when missing (programs are filed under them)
#   2. rubric 2026.4, made the active rubric (skipped when it is already imported)
#   3. programs with their outcomes and disciplines, read from narxoz.edu.kz
#   4. program passports from data/passports.json (replaces earlier imports; hand edits are kept)
#   5. study plans from data/study_plans.json (the PlatonusAIAdvisor export)
#   6. link-plans: find each course's program in the study plans
set -eu
cd "$(dirname "$0")/.."

cli() {
  echo
  echo "== $*"
  docker compose exec -T api python -m app.cli "$@"
}

cli setup-schools

echo
echo "== import-rubric rubric/2026.4.yaml"
if out=$(docker compose exec -T api python -m app.cli import-rubric rubric/2026.4.yaml 2>&1); then
  echo "$out"
elif echo "$out" | grep -q "already imported"; then
  echo "rubric 2026.4 is already imported, left as it is"
else
  echo "$out"
  exit 1
fi

cli import-programs
cli import-passports data/passports.json
cli import-study-plans data/study_plans.json
cli link-plans

echo
echo "done"
