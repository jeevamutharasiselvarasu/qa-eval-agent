#!/usr/bin/env bash
# S2T QA Agent - one-click start for macOS / Linux.
# First run: creates backend/.venv, installs the Python and Node packages and builds the UI (a few minutes).
# Later runs: reinstalls only what changed, rebuilds the UI and starts the app on http://localhost:$PORT.
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-18080}"
fail() { echo; echo " [!] $1"; echo " README.md section 7 lists common problems."; exit 1; }

PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] <= (3,13) else 1)'; then PY="$c"; break; fi
done
[ -n "$PY" ] || fail "Python 3.11, 3.12 or 3.13 is needed (python.org)."
command -v node >/dev/null 2>&1 || fail "Node.js 22.12 or newer is needed (nodejs.org)."
node -e "const [a,b]=process.versions.node.split('.').map(Number);process.exit(a>22||(a===22&&b>=12)?0:1)" || fail "Node.js is too old: 22.12 or newer is needed."

[ -x backend/.venv/bin/python ] || { echo " [1/4] Creating the Python environment ..."; "$PY" -m venv backend/.venv; }
if ! cmp -s backend/requirements.txt backend/.venv/requirements.installed; then
  echo " [2/4] Installing the Python packages ..."
  backend/.venv/bin/python -m pip install --disable-pip-version-check -q -r backend/requirements.txt
  cp backend/requirements.txt backend/.venv/requirements.installed
else echo " [2/4] Python packages are up to date."; fi

cd frontend
if ! cmp -s package-lock.json node_modules/.package-lock.installed; then
  echo " [3/4] Installing the Node packages ..."
  npm ci --no-audit --no-fund || npm install --no-audit --no-fund
  cp package-lock.json node_modules/.package-lock.installed
else echo " [3/4] Node packages are up to date."; fi
echo " [4/4] Building the UI ..."
npm run build --silent
cd ../backend

echo; echo " Open http://localhost:$PORT   (press Ctrl+C to stop)"; echo
( sleep 4; (command -v open >/dev/null && open "http://localhost:$PORT") || (command -v xdg-open >/dev/null && xdg-open "http://localhost:$PORT") || true ) >/dev/null 2>&1 &
exec .venv/bin/python -m uvicorn app.main:app --port "$PORT"
