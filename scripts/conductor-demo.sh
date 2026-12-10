#!/usr/bin/env bash
# The conductor end to end with stand-in agents: costs nothing, touches nothing of yours.
# It uses a throwaway ARI_HOME and a throwaway clone of this repo, then prints where they are.
# Usage: scripts/conductor-demo.sh
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEMO="$(mktemp -d "${TMPDIR:-/tmp}/ari-conductor-demo.XXXXXX")"
export ARI_HOME="$DEMO/home"
export ARI_CONDUCTOR_REPO="$DEMO/ari"
export ARI_CONDUCTOR_BASE="$(git -C "$REPO" rev-parse --abbrev-ref HEAD)"
export ARI_CONDUCTOR_WORKERS=stub
export PYTHONPATH="$REPO/services/ari-core/src${PYTHONPATH:+:$PYTHONPATH}"
PY="${PYTHON:-python3}"
coord() { "$PY" -m ari_core.modules.conductor "$@"; }
step() { printf '\n== %s\n' "$*"; }

git clone -q "$REPO" "$ARI_CONDUCTOR_REPO"
git -C "$ARI_CONDUCTOR_REPO" checkout -q "$ARI_CONDUCTOR_BASE"
git -C "$ARI_CONDUCTOR_REPO" config user.name "ARI demo"
git -C "$ARI_CONDUCTOR_REPO" config user.email "demo@localhost"

step "1. Two tasks on different files: docs go to Claude, code goes to Codex"
coord add "Explain the conductor in the docs" --paths docs/conductor-demo-a.md
coord add "Fix the parser bug in the code" --paths services/demo_b.py
coord add "Fix the parser bug in the code" --paths services/demo_b.py   # same job: not added twice

step "2. One tick runs both agents side by side, each on its own branch"
coord tick --stub

step "3. Status: both branches wait on you, so nothing new starts"
coord status

step "4. The other agent reviews one branch"
BUILT="$(coord status --json | "$PY" -c 'import json,sys; t=[t for t in json.load(sys.stdin)["tasks"] if t["status"]=="built"]; print(t[0]["task_id"])')"
coord review "$BUILT"
coord tick --stub

step "5. Claude hits a usage limit mid-task; Codex picks it up from the checkpoint"
for task in $(coord status --json | "$PY" -c 'import json,sys; print(" ".join(t["task_id"] for t in json.load(sys.stdin)["tasks"] if t["status"]=="built"))'); do
  coord done "$task"   # you accept both branches
done
ARI_CONDUCTOR_STUB_LIMIT=claude coord add "Write the release notes" --paths docs/conductor-demo-c.md
ARI_CONDUCTOR_STUB_LIMIT=claude coord tick --stub

step "6. ari pause refuses the next tick"
"$PY" -c 'from ari_core.core import pause; pause.pause("demo")'
coord add "Tidy the readme" --paths README.md
coord tick --stub || true
"$PY" -c 'from ari_core.core import pause; pause.resume()'

step "7. What every run used"
coord usage --runs

printf '\nDemo files: %s\nBranches:   git -C %s branch --list "coord/*"\n' "$DEMO" "$ARI_CONDUCTOR_REPO"
