#!/usr/bin/env bash
# Launch Mint's copied embedded store from Windows Git Bash.
set -euo pipefail
SECONDS=0
cd "$(dirname "$0")/.."
app="$PWD"
engine_rev=5a4fc4ddc17819f561f4e92c626b1c14ae58eb8c
engine_repo=https://github.com/aiassistsecure/nedb.git
upgrade=false
case "$#:${1:-}" in
  0:) ;;
  1:--latest) upgrade=true ;;
  *) echo "Usage: bash scripts/mint_checkpoint_server.sh [--latest]" >&2; exit 2 ;;
esac
checkpoint=opensalon_mint/checkpoints/native-live-v1.bin

if [[ -n ${MINT_TEST_ROOT:-} ]]; then
  root="$(cd "$MINT_TEST_ROOT" && pwd)"
else
  roots=()
  for candidate in "$HOME"/coderunner/mint-hydration-*; do
    if [[ -s "$candidate/$checkpoint" && -f "$candidate/venv/Scripts/python.exe" ]]; then
      roots+=("$candidate")
    fi
  done
  if (( ${#roots[@]} != 1 )); then
    echo 'Set MINT_TEST_ROOT to the test copy containing the checkpoint and venv.' >&2
    exit 1
  fi
  root="${roots[0]}"
fi

py="$root/venv/Scripts/python.exe"
[[ -f "$py" && -d "$root/opensalon_mint/indexes" && -s "$root/$checkpoint" ]] || {
  echo "Missing test venv, indexes, or checkpoint in $root" >&2
  exit 1
}
selected="$root/checkpoint-launch/selected-revision"
if [[ "$upgrade" == true ]]; then
  remote_head="$(git ls-remote --exit-code "$engine_repo" HEAD)"
  engine_rev="${remote_head%%$'\t'*}"
  echo "NEDB remote HEAD: $engine_rev"
elif [[ -f "$selected" ]]; then
  engine_rev="$(cat "$selected")"
fi
[[ "$engine_rev" =~ ^[[:xdigit:]]{40}$ ]] || { echo "Invalid NEDB revision: $engine_rev" >&2; exit 1; }
cache="$root/checkpoint-launch/$engine_rev"
mkdir -p "$cache"
fingerprint() {
  "$py" -c 'import hashlib, nedb._native as n; from pathlib import Path; print(hashlib.sha256(Path(n.__file__).read_bytes()).hexdigest())'
}
current="$(fingerprint 2>/dev/null || true)"
if [[ -z "$current" || ! -s "$cache/installed.sha256" || "$current" != "$(cat "$cache/installed.sha256")" ]]; then
  echo "Preparing patched native engine (first launch may take several minutes)."
  "$py" -m pip install -r "$app/requirements.txt" 'maturin>=1.5,<2'
  if [[ ! -d "$cache/source/.git" ]]; then
    git init -q "$cache/source"
  fi
  if ! git -C "$cache/source" cat-file -e "$engine_rev^{commit}" 2>/dev/null; then
    git -C "$cache/source" fetch --depth 1 "$engine_repo" "$engine_rev"
  fi
  git -C "$cache/source" checkout -q --detach "$engine_rev"
  bash "$cache/source/scripts/stage_maturin.sh"
  wheels="$(mktemp -d "$cache/wheels-XXXXXX")"
  (
    cd "$cache/source/rust/crates/nedb-py"
    "$py" -m maturin build --release --interpreter "$(cygpath -w "$py")" --out "$(cygpath -w "$wheels")"
  )
  "$py" -m pip install --force-reinstall --no-deps "$wheels"/*.whl
  installed="$(fingerprint)"
  expected="$("$py" -c 'import hashlib, sys, zipfile; z = zipfile.ZipFile(sys.argv[1]); (binding,) = [p for p in z.namelist() if p.startswith("nedb/_native") and p.endswith(".pyd")]; print(hashlib.sha256(z.read(binding)).hexdigest())' "$wheels"/*.whl)"
  [[ "$installed" == "$expected" ]] || { echo "Loaded binding differs from the built wheel" >&2; exit 1; }
  echo "$installed" > "$cache/installed.sha256"
  current="$installed"
fi

if [[ "$upgrade" == true ]]; then
  selection_tmp="$(mktemp "$selected.XXXXXX")"
  echo "$engine_rev" > "$selection_tmp"
  mv -f "$selection_tmp" "$selected"
fi
echo "Embedded NEDB revision $engine_rev | native SHA-256 $current"
"$py" -c 'import nedb._native as n; from importlib.metadata import version; print("nedb-engine", version("nedb-engine"), "|", n.__file__)'

export NEDB_DATA_DIR="$(cygpath -w "$root")"
export POSTGRES_DB=opensalon_mint OPENSALON_NEDB_EMBEDDED=1 NITRO_NEDB_HYDRATION=true
export OPENSALON_DEFER_TILL=1
export DJANGO_SETTINGS_MODULE=opensalon.settings
unset OPENSALON_USE_SQLITE NEDB_SHARED_OPEN
echo "Engine ready (+${SECONDS}s). Preparing static files..."
"$py" manage.py collectstatic --noinput --verbosity 0
export MINT_LAUNCH_PREP_SECONDS="$SECONDS"
echo "Static files ready (+${SECONDS}s). Starting Django..."
exec "$py" -u - <<'PY'
import os
import re
from time import perf_counter
from pathlib import Path

launch = perf_counter() - int(os.environ["MINT_LAUNCH_PREP_SECONDS"])

from opensalon.wsgi import application
from django.db import connection
from opensalon.backends.nedb.embedded import core_for, db_dir
from waitress import create_server

cfg = connection.settings_dict
print("Opening", Path(db_dir(cfg["NAME"], cfg)).resolve(), flush=True)
started = perf_counter()
core = core_for(cfg["NAME"], cfg)
print(f"Store open in {perf_counter() - started:.2f}s (+{perf_counter() - launch:.2f}s)", flush=True)

def timed_daybook(environ, start_response):
    path = environ.get("PATH_INFO")
    if path not in ("/", "/daybook/fragment/", "/daybook/pack/"):
        return application(environ, start_response)
    began = perf_counter()
    queries = 0
    sql_seconds = 0.0
    slowest = 0.0
    slowest_table = ""

    def measure(execute, sql, params, many, context):
        nonlocal queries, sql_seconds, slowest, slowest_table
        tick = perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            elapsed = perf_counter() - tick
            queries += 1
            sql_seconds += elapsed
            if elapsed > slowest:
                slowest = elapsed
                table = re.search(r'\bFROM\s+"([a-zA-Z0-9_]+)"', sql, re.I)
                slowest_table = table[1] if table else "unknown table"

    def headers(status, values, exc_info=None):
        elapsed = perf_counter() - began
        print(f"{path} HTTP {status.split()[0]} in {elapsed:.2f}s; "
              f"{queries} SQL calls, {sql_seconds:.2f}s total, {slowest:.2f}s longest ({slowest_table or 'no queries'})",
              flush=True)
        return start_response(status, values, exc_info)

    with connection.execute_wrapper(measure):
        return application(environ, headers)

server = create_server(timed_daybook, host="127.0.0.1", port=8001)
print(f"Listening at +{perf_counter() - launch:.2f}s: http://127.0.0.1:8001/", flush=True)
server.run()
PY
