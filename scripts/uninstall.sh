#!/usr/bin/env bash
# Removes a portable optogram installation (Linux/macOS, Bash 3.2 compatible).
set -eu
set -o pipefail

ASSUME_YES=0
SKIP_KEYCHAIN=0
for arg in "$@"; do
    case "$arg" in
        --yes|-y) ASSUME_YES=1 ;;
        --skip-keychain) SKIP_KEYCHAIN=1 ;;
        -h|--help) printf 'Usage: uninstall.sh [--yes] [--skip-keychain]\n'; exit 0 ;;
        *) printf 'uninstall.sh: unknown option: %s\n' "$arg" >&2; exit 2 ;;
    esac
done

die() { printf 'uninstall.sh: %s\n' "$*" >&2; exit 1; }
warn() { printf 'Warning: %s\n' "$*" >&2; }

main() {
    local root state_path
    root="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    state_path="$root/install-state.json"

    [ -f "$state_path" ] || die "This directory is not a optogram portable installation: $root"
    case "$root" in
        /|/bin|/boot|/dev|/etc|/lib|/opt|/proc|/root|/run|/sbin|/srv|/sys|/tmp|/usr|/var|/home|/Users|/System|/Library|/Applications|/private|"${HOME:-/nonexistent}")
            die "Refusing to remove a system or home directory: $root" ;;
    esac

    if [ "$ASSUME_YES" -ne 1 ]; then
        printf "Delete optogram, all sessions, credentials, models and caches under '%s'? Type DELETE to continue: " "$root"
        local answer=""
        read -r answer || true
        if [ "$answer" != "DELETE" ]; then
            printf 'Uninstall cancelled\n'
            return 0
        fi
    fi

    local python=""
    if [ -x "$root/runtime/venv/bin/python3" ]; then python="$root/runtime/venv/bin/python3"
    elif [ -x "$root/runtime/venv/bin/python" ]; then python="$root/runtime/venv/bin/python"
    elif command -v python3 >/dev/null 2>&1; then python="$(command -v python3)"
    fi

    # Clear system keyring secrets before changing configs or deleting their references.
    # A broken runtime needs an explicit escape hatch; print non-secret account references
    # so --skip-keychain never hides which entries require manual removal.
    local credential_ref="$root/data/private/bilibili.keyring"
    local vision_ref="$root/data/private/vision.keyring"
    if [ "$SKIP_KEYCHAIN" -eq 1 ]; then
        warn "Skipping system-keychain cleanup; delete service 'optogram' entries manually."
        local reference
        for reference in "$credential_ref" "$vision_ref"; do
            if [ -f "$reference" ]; then
                printf 'optogram keychain account: ' >&2
                cat "$reference" >&2
                printf '\n' >&2
            fi
        done
    elif [ -f "$credential_ref" ] || [ -f "$vision_ref" ]; then
        [ -x "$root/optogram" ] \
            || die "The runtime is unavailable; repair it with install.sh --rebuild-runtime, or rerun with --skip-keychain and remove the printed accounts manually."
        "$root/optogram" credential delete </dev/null >&2 \
            || die "Credential cleanup failed; unlock the keychain and retry, or use --skip-keychain. The portable root was not removed."
        "$root/optogram" model delete </dev/null >&2 \
            || die "Model-key cleanup failed; unlock the keychain and retry, or use --skip-keychain. The portable root was not removed."
    fi

    if [ -x "$root/optogram" ]; then
        OPTOGRAM_REAL_HOME="${HOME:-}" "$root/optogram" setup --remove </dev/null >/dev/null 2>&1 \
            || warn "Could not run 'optogram setup --remove'; falling back to direct OpenCode config cleanup."
    fi

    if [ -n "$python" ]; then
        "$python" - "$state_path" "$root" "$root/app/integrations/opencode" <<'PYEOF' || warn "Could not read install state; remove optogram plugin entries from OpenCode configs manually."
import json, os, sys

_, state_path, root, plugin_path = sys.argv[:4]
with open(state_path, "r", encoding="utf-8-sig") as handle:
    state = json.load(handle)
roots = {root}
if isinstance(state.get("root"), str):
    roots.add(state["root"])
plugin_paths = {plugin_path}
if isinstance(state.get("root"), str):
    plugin_paths.add(os.path.join(state["root"], "app", "integrations", "opencode"))

def owned(item):
    if not isinstance(item, dict):
        return False
    options = item.get("options")
    return item.get("package") in plugin_paths or (isinstance(options, dict) and options.get("root") in roots)

for config_path in state.get("openCodeConfigs") or []:
    if not isinstance(config_path, str) or not os.path.isfile(config_path):
        continue
    try:
        with open(config_path, "r", encoding="utf-8-sig") as handle:
            config = json.load(handle)
        if isinstance(config, dict) and isinstance(config.get("plugins"), list):
            config["plugins"] = [item for item in config["plugins"] if not owned(item)]
            tmp = config_path + ".optogram.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(config, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            os.replace(tmp, config_path)
    except Exception as error:
        sys.stderr.write("Warning: could not edit '%s'. Remove the optogram plugin entry manually: %s\n" % (config_path, error))
PYEOF
    else
        warn "No Python found; remove optogram plugin entries from OpenCode configs manually."
    fi

    # Stop any running mcp-proxy.mjs or worker referencing this portable root before deleting it.
    if command -v pkill >/dev/null 2>&1; then
        pkill -f "$root/app/integrations/opencode/mcp-proxy.mjs" 2>/dev/null || true
        pkill -f "$root/runtime/venv/bin/python" 2>/dev/null || true
    fi

    cd "$(dirname "$root")"
    rm -rf -- "$root"
    if [ -e "$root" ]; then
        die "Some files remain under $root. Close processes using that directory and retry."
    fi
    printf 'optogram and all portable data were removed from %s\n' "$root"
}

main
exit $?
