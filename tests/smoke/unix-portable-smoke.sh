#!/usr/bin/env bash
# Linux/macOS portable install smoke test. Downloads uv and dependencies (network required).
set -eu
set -o pipefail

SOURCE="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASE="$(mktemp -d "${TMPDIR:-/tmp}/optogram-smoke.XXXXXX")"
ROOT="$BASE/root"
PROJECT="$BASE/project"

cleanup() {
    if [ -n "${BASE:-}" ] && [ -d "$BASE" ]; then rm -rf "$BASE"; fi
}
trap cleanup EXIT

fail() { printf 'SMOKE FAIL: %s\n' "$*" >&2; exit 1; }

mkdir -p "$PROJECT"

if bash "$SOURCE/scripts/install.sh" --root / --dry-run >/dev/null 2>&1; then
    fail "Installer did not reject the filesystem root"
fi
if bash "$SOURCE/scripts/install.sh" --root /usr/optogram-forbidden --dry-run >/dev/null 2>&1; then
    fail "Installer did not reject a system path"
fi
bash "$SOURCE/scripts/install.sh" --root "$ROOT" --profile core --opencode-project "$PROJECT" --dry-run >/dev/null \
    || fail "Dry run failed"
[ ! -e "$ROOT" ] || fail "Dry run created the root"

install_once() {
    bash "$SOURCE/scripts/install.sh" --root "$ROOT" --profile core --opencode-project "$PROJECT" \
        --skip-doctor --keep-install-cache
}
install_once || fail "Installer failed"
install_once || fail "Idempotent upgrade failed"

PY="$ROOT/runtime/venv/bin/python3"
[ -x "$PY" ] || PY="$ROOT/runtime/venv/bin/python"
[ -x "$ROOT/runtime/venv/bin/python3" ] || [ -x "$ROOT/runtime/venv/bin/python" ] || fail "Missing venv python"
for path in "$ROOT/optogram" "$ROOT/uninstall.sh" "$ROOT/install-state.json" "$PROJECT/opencode.json"; do
    [ -f "$path" ] || fail "Missing installed file: $path"
done
[ -x "$ROOT/optogram" ] || fail "Launcher is not executable"
[ -x "$ROOT/uninstall.sh" ] || fail "uninstall.sh is not executable"

"$ROOT/optogram" paths >/dev/null || fail "paths command failed"
"$ROOT/optogram" cache status >/dev/null || fail "cache status failed"
"$ROOT/optogram" session fork default child >/dev/null || fail "session fork failed"
"$ROOT/optogram" session delete child --yes >/dev/null || fail "session delete failed"

OPTOGRAM_HOME="$ROOT" "$PY" \
    -c "from optogram.mcp_server import mcp; assert mcp.name == 'optogram'" || fail "MCP import failed"

"$PY" -c "
import json, sys
config = json.load(open(sys.argv[1]))
assert len(config['plugins']) == 1, 'OpenCode registration missing or duplicated'
" "$PROJECT/opencode.json" || fail "OpenCode registration check failed"

# Capture the interpreter before uninstall deletes the runtime.
CHECK_PY="$(command -v python3 || command -v python || true)"
bash "$ROOT/uninstall.sh" --yes || fail "Uninstall failed"
[ ! -e "$ROOT" ] || fail "Portable root survived uninstall"
if [ -n "$CHECK_PY" ]; then
    "$CHECK_PY" -c "
import json, sys
assert json.load(open(sys.argv[1]))['plugins'] == []
" "$PROJECT/opencode.json" || fail "OpenCode plugin entry survived uninstall"
else
    grep -q '"package"' "$PROJECT/opencode.json" && fail "OpenCode plugin entry survived uninstall"
fi

printf 'PORTABLE_SMOKE_OK\n'
