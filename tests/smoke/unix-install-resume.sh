#!/usr/bin/env bash
# No-network regression: a failed first install remains resumable.
set -eu
set -o pipefail

SOURCE="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASE="$(mktemp -d "${TMPDIR:-/tmp}/optogram-resume.XXXXXX")"
ROOT="$BASE/root"
FAKE_BIN="$BASE/fake-bin"
OUTPUT="$BASE/second-run.log"
cleanup() {
    if [ -n "${BASE:-}" ] && [ -d "$BASE" ]; then rm -rf "$BASE"; fi
}
trap cleanup EXIT
fail() { printf 'RESUME FAIL: %s\n' "$*" >&2; exit 1; }

mkdir -p "$FAKE_BIN"
cat > "$FAKE_BIN/uv" <<'EOF'
#!/bin/sh
exit 42
EOF
chmod 755 "$FAKE_BIN/uv"

if PATH="$FAKE_BIN:$PATH" bash "$SOURCE/scripts/install.sh" \
    --root "$ROOT" --profile core --skip-doctor >"$OUTPUT" 2>&1; then
    fail "Fake uv unexpectedly succeeded"
fi
[ -f "$ROOT/install-state.json" ] || fail "Failure left no ownership state"

if PATH="$FAKE_BIN:$PATH" bash "$SOURCE/scripts/install.sh" \
    --root "$ROOT" --profile core --skip-doctor >"$OUTPUT" 2>&1; then
    fail "Fake uv unexpectedly succeeded on the resumed install"
fi
if grep -q "Refusing to use a non-empty directory" "$OUTPUT"; then
    cat "$OUTPUT" >&2
    fail "Second run rejected the interrupted installation"
fi
grep -q "uv python install failed" "$OUTPUT" \
    || { cat "$OUTPUT" >&2; fail "Second run did not reach the dependency step"; }

printf 'INSTALL_RESUME_OK\n'
