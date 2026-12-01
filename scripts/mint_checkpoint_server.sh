#!/usr/bin/env bash
# Launch Mint's copied embedded store from Windows Git Bash.
set -euo pipefail
cd "$(dirname "$0")/.."
app="$PWD"
engine_rev=26b385fb8f2c1a1f337624db66156a349a588a2f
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
    git -C "$cache/source" fetch --depth 1 https://github.com/aiassistsecure/nedb.git "$engine_rev"
  fi
  git -C "$cache/source" checkout -q --detach "$engine_rev"
  bash "$cache/source/scripts/stage_maturin.sh"
  wheels="$(mktemp -d "$cache/wheels-XXXXXX")"
  (
    cd "$cache/source/rust/crates/nedb-py"
    "$py" -m maturin build --release --interpreter "$(cygpath -w "$py")" --out "$(cygpath -w "$wheels")"
  )
  "$py" -m pip install --force-reinstall --no-deps "$wheels"/*.whl
  fingerprint > "$cache/installed.sha256"
fi

export NEDB_DATA_DIR="$(cygpath -w "$root")"
export POSTGRES_DB=opensalon_mint OPENSALON_NEDB_EMBEDDED=1 NITRO_NEDB_HYDRATION=true
export DJANGO_SETTINGS_MODULE=opensalon.settings
unset OPENSALON_USE_SQLITE NEDB_SHARED_OPEN
"$py" manage.py collectstatic --noinput --verbosity 0
exec "$py" -u - <<'PY'
from time import perf_counter
from pathlib import Path

from opensalon.wsgi import application
from django.db import connection
from opensalon.backends.nedb.embedded import core_for, db_dir
from waitress import serve

cfg = connection.settings_dict
print("Opening", Path(db_dir(cfg["NAME"], cfg)).resolve(), flush=True)
started = perf_counter()
core = core_for(cfg["NAME"], cfg)
print(f"Store open in {perf_counter() - started:.2f}s. Daybook: http://127.0.0.1:8001/", flush=True)
serve(application, host="127.0.0.1", port=8001)
PY
