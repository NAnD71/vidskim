#!/usr/bin/env bash
# Portable optogram installer for Linux and macOS (Bash 3.2 compatible).
# All application writes stay under the installation root, except an OpenCode
# config explicitly requested with --global or --opencode-project.
set -eu
set -o pipefail

ROOT="${OPTOGRAM_ROOT:-}"
PROFILE="${OPTOGRAM_PROFILE:-}"
WHISPER_MODEL="${OPTOGRAM_WHISPER_MODEL:-}"
OPENCODE_PROJECT=""
USE_GLOBAL=0
RECONFIGURE=0
SKIP_DOCTOR=0
KEEP_CACHE=0
REBUILD=0
DRY_RUN=0
AGENTS="${OPTOGRAM_AGENTS:-}"
ASSUME_YES=0
if [ "${OPTOGRAM_YES:-0}" = "1" ] || [ "${OPTOGRAM_YES:-}" = "true" ]; then
    ASSUME_YES=1
fi
VERSION="${OPTOGRAM_VERSION:-}"
GITHUB_REPO="${OPTOGRAM_REPO:-}"

die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*" >&2; }

usage() {
    cat <<'EOF'
Usage: install.sh [options]
  --root PATH               Installation root (default: ./optogram)
  --profile core|full       Dependency profile (inherits existing state, default: full)
  --whisper-model MODEL     Local Whisper model: small|large-v3|none (inherits existing state)
  -a, --agent NAME          Configure harness(es): opencode, claude, codex, cursor, pi, dsh, '*', or 'none' (repeatable)
  -y, --yes                 Auto-configure every detected AI harness without prompting
  --reconfigure             Run stateful reconfiguration after install/update
  --repo OWNER/REPO         Override GitHub repository slug (default: NAnD71/optogram)
  --version TAG             Install a specific GitHub release tag (remote mode, e.g. v0.2.0)
  --opencode-project PATH   Register the plugin in PATH/opencode.json
  --global                  Register the plugin in ~/.config/opencode/opencode.json
  --skip-doctor             Skip 'doctor --fix'
  --keep-install-cache      Keep the uv cache and downloaded archives
  --rebuild-runtime         Recreate the virtual environment
  --dry-run                 Print the plan as JSON and change nothing
EOF
}

json_escape() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }

need_value() { [ "$2" -ge 2 ] || die "Option $1 requires a value"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --root) need_value "$1" $#; ROOT="$2"; shift 2 ;;
        --root=*) ROOT="${1#--root=}"; shift ;;
        --profile) need_value "$1" $#; PROFILE="$2"; shift 2 ;;
        --profile=*) PROFILE="${1#--profile=}"; shift ;;
        --whisper-model) need_value "$1" $#; WHISPER_MODEL="$2"; shift 2 ;;
        --whisper-model=*) WHISPER_MODEL="${1#--whisper-model=}"; shift ;;
        -a|--agent) need_value "$1" $#; AGENTS="${AGENTS:+$AGENTS,}$2"; shift 2 ;;
        --agent=*) AGENTS="${AGENTS:+$AGENTS,}${1#--agent=}"; shift ;;
        -y|--yes) ASSUME_YES=1; shift ;;
        --reconfigure) RECONFIGURE=1; shift ;;
        --repo) need_value "$1" $#; GITHUB_REPO="$2"; shift 2 ;;
        --repo=*) GITHUB_REPO="${1#--repo=}"; shift ;;
        --version) need_value "$1" $#; VERSION="$2"; shift 2 ;;
        --version=*) VERSION="${1#--version=}"; shift ;;
        --opencode-project) need_value "$1" $#; OPENCODE_PROJECT="$2"; shift 2 ;;
        --opencode-project=*) OPENCODE_PROJECT="${1#--opencode-project=}"; shift ;;
        --global) USE_GLOBAL=1; shift ;;
        --skip-doctor) SKIP_DOCTOR=1; shift ;;
        --keep-install-cache) KEEP_CACHE=1; shift ;;
        --rebuild-runtime) REBUILD=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "Unknown option: $1" ;;
    esac
done

if [ -n "$PROFILE" ]; then
    case "$PROFILE" in core|full) ;; *) die "--profile must be core or full" ;; esac
fi

REAL_HOME="${HOME:-}"
[ -n "$REAL_HOME" ] || die "HOME is not set"
OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"

# Resolve a path to an absolute, symlink-free-where-possible form without requiring it to exist.
abs_path() {
    local p="$1" tail="" base part
    case "$p" in
        "~") p="$REAL_HOME" ;;
        "~/"*) p="$REAL_HOME/${p#\~/}" ;;
    esac
    case "$p" in /*) ;; *) p="$PWD/$p" ;; esac
    case "/$p/" in */../*|*/./*) die "Path must not contain '.' or '..' segments: $1" ;; esac
    while [ "${p%/}" != "$p" ] && [ "$p" != "/" ]; do p="${p%/}"; done
    while [ ! -d "$p" ] && [ "$p" != "/" ]; do
        part="$(basename "$p")"
        tail="/$part$tail"
        p="$(dirname "$p")"
    done
    base="$(cd -P "$p" && pwd)"
    if [ "$base" = "/" ]; then printf '%s' "$tail"; else printf '%s%s' "$base" "$tail"; fi
}

assert_safe_root() {
    local full="$1"
    [ -n "$full" ] && [ "$full" != "/" ] || die "A filesystem root is not a valid installation directory"
    case "$full" in
        /|/bin|/boot|/dev|/etc|/lib|/lib32|/lib64|/opt|/proc|/root|/run|/sbin|/srv|/sys|/tmp|/usr|/var|/mnt|/media|/home|/Users|/Volumes|/System|/Library|/Applications|/private|/private/var|/private/tmp|/private/etc|/cores|/snap)
            die "Refusing a system directory: $full" ;;
        /bin/*|/boot/*|/dev/*|/etc/*|/lib/*|/lib32/*|/lib64/*|/proc/*|/sbin/*|/sys/*|/usr/*|/System/*|/Library/*|/Applications/*|/snap/*)
            die "Refusing a system directory: $full" ;;
    esac
    [ "$full" != "$REAL_HOME" ] || die "Refusing the home directory itself: $full"
    case "$REAL_HOME/" in "$full"/*) die "Refusing a parent of the home directory: $full" ;; esac
}

default_root() {
    printf '%s' "$PWD/optogram"
}

download_file() {
    local url="$1" dest="$2"
    if command -v curl >/dev/null 2>&1; then
        curl --http1.1 --retry 3 --retry-delay 2 --connect-timeout 30 -fsSL -o "$dest" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget --tries=3 --timeout=60 -q -O "$dest" "$url"
    else
        die "curl or wget is required for remote installation"
    fi
}

sha256_file() {
    local target="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$target" | awk '{print tolower($1)}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$target" | awk '{print tolower($1)}'
    else
        die "sha256sum or shasum is required to verify download integrity"
    fi
}

verify_sha256_file() {
    local target="$1" expected="$2" label="$3"
    expected="$(printf '%s' "$expected" | tr '[:upper:]' '[:lower:]')"
    [ "${#expected}" -eq 64 ] || die "Invalid SHA-256 checksum for $label"
    local actual
    actual="$(sha256_file "$target")"
    if [ "$actual" != "$expected" ]; then
        rm -f "$target"
        die "SHA-256 checksum mismatch for $label (expected $expected, got $actual)"
    fi
}

fetch_remote_source() {
    local dest_dir="$1" archive="$ROOT/cache/downloads/optogram-src.tar.gz"
    rm -rf "$dest_dir"
    mkdir -p "$dest_dir"
    local urls=""
    if [ -n "$VERSION" ]; then
        urls="https://github.com/$GITHUB_REPO/releases/download/$VERSION/optogram-$VERSION.tar.gz
https://github.com/$GITHUB_REPO/archive/refs/tags/$VERSION.tar.gz"
    else
        urls="https://github.com/$GITHUB_REPO/releases/latest/download/optogram-src.tar.gz
https://github.com/$GITHUB_REPO/archive/refs/heads/main.tar.gz"
    fi
    local ok=0 url downloaded_url=""
    for url in $urls; do
        log "Downloading optogram source from $url"
        if download_file "$url" "$archive" 2>/dev/null; then
            ok=1
            downloaded_url="$url"
            break
        fi
    done
    [ "$ok" -eq 1 ] || die "Failed to download optogram source archive from GitHub ($GITHUB_REPO)"
    case "$downloaded_url" in
        */releases/download/*|*/releases/latest/download/*)
            local sums_url="${downloaded_url%/*}/SHA256SUMS.txt"
            local sums_file="$ROOT/cache/downloads/SHA256SUMS.txt"
            local asset_name="${downloaded_url##*/}"
            if download_file "$sums_url" "$sums_file" 2>/dev/null; then
                local expected
                expected="$(awk -v f="$asset_name" '{n=$NF; sub(/^\*/, "", n); if (n == f) {print $1; exit}}' "$sums_file")"
                if [ -n "$expected" ]; then
                    verify_sha256_file "$archive" "$expected" "$asset_name"
                fi
            fi
            ;;
    esac
    tar -xzf "$archive" -C "$dest_dir" || die "Failed to extract optogram source archive"
    local found=""
    found="$(find "$dest_dir" -maxdepth 2 -type f -name pyproject.toml | head -n 1 || true)"
    [ -n "$found" ] || die "Downloaded archive does not contain pyproject.toml"
    dirname "$found"
}

main() {
    local script_dir="" source_root="" state_path plan_python remote_mode=0
    if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
        script_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
        source_root="$(dirname "$script_dir")"
    fi
    if [ -z "$source_root" ] || [ ! -f "$source_root/pyproject.toml" ] || [ ! -f "$source_root/src/cli.py" ]; then
        remote_mode=1
    fi

    if [ -z "$ROOT" ]; then ROOT="$(default_root)"; fi
    ROOT="$(abs_path "$ROOT")"
    assert_safe_root "$ROOT"
    state_path="$ROOT/install-state.json"

    if [ -n "$OPENCODE_PROJECT" ]; then
        OPENCODE_PROJECT="$(abs_path "$OPENCODE_PROJECT")"
    fi

    # Inherit persisted settings when flags/env vars are omitted on re-run or update.
    local had_existing_state=0 previous_profile="" previous_whisper="" previous_repo=""
    if [ -f "$state_path" ]; then
        had_existing_state=1
        previous_profile="$(sed -n 's/^[[:space:]]*"profile"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$state_path" | head -n 1)"
        previous_whisper="$(sed -n 's/^[[:space:]]*"whisperModel"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$state_path" | head -n 1)"
        previous_repo="$(sed -n 's/^[[:space:]]*"repo"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$state_path" | head -n 1)"
    fi
    if [ -z "$PROFILE" ]; then
        case "$previous_profile" in
            core|full) PROFILE="$previous_profile" ;;
            *) PROFILE="full" ;;
        esac
    fi
    if [ -z "$WHISPER_MODEL" ]; then
        case "$previous_whisper" in
            small|large-v3|none) WHISPER_MODEL="$previous_whisper" ;;
            *)
                if [ "$PROFILE" = "core" ]; then WHISPER_MODEL="none"; else WHISPER_MODEL="small"; fi
                ;;
        esac
    fi
    if [ "$PROFILE" = "core" ]; then
        WHISPER_MODEL="none"
    fi
    case "$WHISPER_MODEL" in small|large-v3|none) ;; *) die "--whisper-model must be small, large-v3, or none" ;; esac
    if [ -z "$GITHUB_REPO" ]; then
        if [ -n "$previous_repo" ]; then GITHUB_REPO="$previous_repo"; else GITHUB_REPO="NAnD71/optogram"; fi
    fi
    case "$GITHUB_REPO" in [nN][aA][nN][dD]71/[vV][iI][dD][sS][kK][iI][mM]) GITHUB_REPO="NAnD71/optogram" ;; esac

    if [ "$DRY_RUN" -eq 1 ]; then
        local project_json="null" src_mode="local" reuse_json="false"
        if [ -n "$OPENCODE_PROJECT" ]; then project_json="\"$(json_escape "$OPENCODE_PROJECT")\""; fi
        if [ "$remote_mode" -eq 1 ]; then src_mode="github"; fi
        if [ "$had_existing_state" -eq 1 ]; then reuse_json="true"; fi
        printf '{\n'
        printf '  "root": "%s",\n' "$(json_escape "$ROOT")"
        printf '  "profile": "%s",\n' "$PROFILE"
        printf '  "whisperModel": "%s",\n' "$WHISPER_MODEL"
        printf '  "sourceMode": "%s",\n' "$src_mode"
        printf '  "repo": "%s",\n' "$(json_escape "$GITHUB_REPO")"
        printf '  "reusingExistingState": %s,\n' "$reuse_json"
        printf '  "app": "%s",\n' "$(json_escape "$ROOT/app")"
        printf '  "python": "%s",\n' "$(json_escape "$ROOT/runtime/venv/bin/python3")"
        printf '  "data": "%s",\n' "$(json_escape "$ROOT/data")"
        printf '  "cache": "%s",\n' "$(json_escape "$ROOT/cache")"
        printf '  "platform": "%s-%s",\n' "$OS_NAME" "$ARCH_NAME"
        printf '  "globalPathModified": false,\n'
        printf '  "globalPackageInstall": false,\n'
        printf '  "openCodeProject": %s,\n' "$project_json"
        if [ "$USE_GLOBAL" -eq 1 ]; then printf '  "openCodeGlobal": true\n'; else printf '  "openCodeGlobal": false\n'; fi
        printf '}\n'
        return 0
    fi

    case "$source_root/" in
        "$ROOT"/*) die "The installer source lives inside the target root; run it from a source checkout." ;;
    esac
    if [ -e "$ROOT" ] && [ ! -d "$ROOT" ]; then die "Root exists and is not a directory: $ROOT"; fi
    if [ -d "$ROOT" ] && [ -n "$(ls -A "$ROOT" 2>/dev/null)" ] && [ ! -f "$state_path" ]; then
        die "Refusing to use a non-empty directory not owned by optogram: $ROOT"
    fi
    if [ -n "$OPENCODE_PROJECT" ] && [ ! -d "$OPENCODE_PROJECT" ]; then
        die "OpenCode project does not exist: $OPENCODE_PROJECT"
    fi

    # Mark ownership before any network/runtime work so an interrupted first install
    # can be rerun without looking like an unrelated non-empty directory.
    mkdir -p "$ROOT"
    if [ ! -f "$state_path" ]; then
        cat > "$state_path" <<EOF
{
  "version": 1,
  "root": "$(json_escape "$ROOT")",
  "profile": "$PROFILE",
  "openCodeConfigs": []
}
EOF
    fi
    local d
    for d in app bin cache/temp cache/downloads cache/uv cache/models cache/xdg cache/pip cache/pyc \
             data/sessions data/private home logs run runtime backups; do
        mkdir -p "$ROOT/$d"
    done

    # Every package manager and model cache used by the installer is redirected.
    export HOME="$ROOT/home"
    export TMPDIR="$ROOT/cache/temp"
    export TEMP="$ROOT/cache/temp"
    export TMP="$ROOT/cache/temp"
    export UV_CACHE_DIR="$ROOT/cache/uv"
    export UV_PYTHON_INSTALL_DIR="$ROOT/runtime/python"
    export UV_PYTHON_BIN_DIR="$ROOT/runtime/python-bin"
    export UV_PYTHON_PREFERENCE="only-managed"
    export PIP_CACHE_DIR="$ROOT/cache/pip"
    export PYTHONPYCACHEPREFIX="$ROOT/cache/pyc"
    export PYTHONIOENCODING="utf-8"
    export HF_HOME="$ROOT/cache/models/hf"
    export HF_HUB_CACHE="$ROOT/cache/models/hf/hub"
    export XDG_CACHE_HOME="$ROOT/cache/xdg"
    export OPTOGRAM_HOME="$ROOT"
    export OPTOGRAM_REAL_HOME="$REAL_HOME"
    export PATH="$ROOT/bin:$ROOT/runtime/venv/bin:$PATH"

    local source_type="local" source_local_path="" source_ref="" source_commit="" source_repo="$GITHUB_REPO"
    if [ "$remote_mode" -eq 1 ]; then
        source_root="$(fetch_remote_source "$ROOT/cache/downloads/src")"
        script_dir="$source_root/scripts"
        source_type="github"
        source_ref="${VERSION:-main}"
    else
        source_local_path="$source_root"
        if [ -d "$source_root/.git" ] && command -v git >/dev/null 2>&1; then
            source_commit="$(git -C "$source_root" rev-parse --short HEAD 2>/dev/null || true)"
            source_ref="$(git -C "$source_root" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
            local origin_url=""
            origin_url="$(git -C "$source_root" remote get-url origin 2>/dev/null || true)"
            case "$origin_url" in
                *github.com*/*)
                    local parsed_repo
                    parsed_repo="$(printf '%s' "$origin_url" | sed -n 's#.*github\.com[:/]\([A-Za-z0-9_.-]*/[A-Za-z0-9_.-]*\)\(\.git\)\{0,1\}/*$#\1#p')"
                    if [ -n "$parsed_repo" ]; then source_repo="$parsed_repo"; fi
                    ;;
            esac
        fi
    fi

    rm -rf "$ROOT/app"
    mkdir -p "$ROOT/app"
    local name
    for name in pyproject.toml README.md src skills integrations; do
        [ -e "$source_root/$name" ] || die "Missing source item: $source_root/$name"
        cp -R "$source_root/$name" "$ROOT/app/"
    done
    cp "$script_dir/uninstall.sh" "$ROOT/uninstall.sh"
    chmod 755 "$ROOT/uninstall.sh"

    local uv=""
    if command -v uv >/dev/null 2>&1; then
        uv="$(command -v uv)"
    else
        uv="$(find "$ROOT/runtime/uv" -type f -name uv 2>/dev/null | head -n 1 || true)"
        if [ -z "$uv" ]; then
            local target
            case "$OS_NAME/$ARCH_NAME" in
                Linux/x86_64|Linux/amd64) target="x86_64-unknown-linux-gnu" ;;
                Linux/aarch64|Linux/arm64) target="aarch64-unknown-linux-gnu" ;;
                Darwin/x86_64) target="x86_64-apple-darwin" ;;
                Darwin/arm64|Darwin/aarch64) target="aarch64-apple-darwin" ;;
                *) die "Unsupported platform for uv bootstrap: $OS_NAME/$ARCH_NAME" ;;
            esac
            local archive="$ROOT/cache/downloads/uv.tar.gz"
            local sums_file="$ROOT/cache/downloads/uv.tar.gz.sha256"
            local url="https://github.com/astral-sh/uv/releases/latest/download/uv-$target.tar.gz"
            log "Downloading uv from $url"
            if command -v curl >/dev/null 2>&1; then
                curl --http1.1 --retry 5 --retry-all-errors --retry-delay 2 \
                    --connect-timeout 30 -fsSL -o "$archive" "$url" || die "Failed to download uv"
                curl --http1.1 --retry 3 --retry-delay 2 \
                    --connect-timeout 30 -fsSL -o "$sums_file" "${url}.sha256" || die "Failed to download uv SHA-256 checksum"
            elif command -v wget >/dev/null 2>&1; then
                wget --tries=5 --timeout=60 -q -O "$archive" "$url" || die "Failed to download uv"
                wget --tries=3 --timeout=30 -q -O "$sums_file" "${url}.sha256" || die "Failed to download uv SHA-256 checksum"
            else
                die "curl or wget is required to download uv"
            fi
            local uv_expected
            uv_expected="$(awk '{print $1; exit}' "$sums_file")"
            verify_sha256_file "$archive" "$uv_expected" "uv-$target.tar.gz"
            mkdir -p "$ROOT/runtime/uv"
            tar -xzf "$archive" -C "$ROOT/runtime/uv"
            uv="$(find "$ROOT/runtime/uv" -type f -name uv | head -n 1 || true)"
        fi
    fi
    [ -n "$uv" ] && [ -x "$uv" ] || die "Unable to locate a portable uv executable"

    local effective_whisper="$WHISPER_MODEL"
    if [ "$PROFILE" = "core" ]; then
        effective_whisper="none"
    elif [ -z "$effective_whisper" ]; then
        effective_whisper="small"
    fi
    case "$effective_whisper" in small|large-v3|none) ;; *) die "--whisper-model must be small, large-v3, or none" ;; esac

    local pkg_est="~90 MB (fastmcp, Pillow, RapidOCR)"
    if [ "$PROFILE" = "full" ]; then
        pkg_est="~270 MB (fastmcp, Pillow, RapidOCR, faster-whisper)"
    fi
    local whisper_est="skipped (0 MB)"
    case "$effective_whisper" in
        small) whisper_est="~460 MB (downloaded during install -> cache/models/hf)" ;;
        large-v3) whisper_est="~3.0 GB (downloaded during install -> cache/models/hf)" ;;
    esac
    log ""
    log "optogram portable install ($PROFILE · whisper=$effective_whisper) -> $ROOT"
    log "  Large downloads (all under portable root):"
    log "    - Isolated Python 3.12     ~35 MB  (reused if already cached)"
    log "    - Python packages [$PROFILE]  $pkg_est"
    if [ "$SKIP_DOCTOR" -eq 0 ]; then
        log "    - FFmpeg + FFprobe         ~100 MB (portable archive -> bin/)"
        log "    - yt-dlp                   ~16 MB  (portable binary  -> bin/)"
        log "    - Whisper model [$effective_whisper]   $whisper_est"
    fi
    log ""

    "$uv" python install 3.12 || die "uv python install failed"

    local venv="$ROOT/runtime/venv" python=""
    venv_python() {
        if [ -x "$venv/bin/python3" ]; then python="$venv/bin/python3"
        elif [ -x "$venv/bin/python" ]; then python="$venv/bin/python"
        else python=""; fi
    }
    venv_python
    if [ "$REBUILD" -eq 1 ] || { [ -n "$previous_profile" ] && [ "$previous_profile" != "$PROFILE" ]; }; then
        "$uv" venv --clear --python 3.12 "$venv" || die "uv venv failed"
    elif [ -z "$python" ]; then
        "$uv" venv --python 3.12 "$venv" || die "uv venv failed"
    else
        log "Reusing the existing portable venv; changed packages will be updated in place."
    fi
    venv_python
    [ -n "$python" ] || die "Virtual environment has no python executable"
    "$uv" pip install --python "$python" "$ROOT/app[$PROFILE]" || die "Dependency installation failed"

    cat > "$ROOT/optogram" <<'LAUNCHER'
#!/bin/sh
SELF="$0"
while [ -L "$SELF" ]; do
    LINK="$(readlink "$SELF")"
    case "$LINK" in /*) SELF="$LINK" ;; *) SELF="$(dirname "$SELF")/$LINK" ;; esac
done
OPTOGRAM_HOME="$(cd "$(dirname "$SELF")" && pwd -P)"
export OPTOGRAM_HOME
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export PYTHONPYCACHEPREFIX="$OPTOGRAM_HOME/cache/pyc"
export PIP_CACHE_DIR="$OPTOGRAM_HOME/cache/pip"
export UV_CACHE_DIR="$OPTOGRAM_HOME/cache/uv"
export TMPDIR="$OPTOGRAM_HOME/cache/temp"
export TEMP="$OPTOGRAM_HOME/cache/temp"
export TMP="$OPTOGRAM_HOME/cache/temp"
export HF_HOME="$OPTOGRAM_HOME/cache/models/hf"
export HF_HUB_CACHE="$OPTOGRAM_HOME/cache/models/hf/hub"
export XDG_CACHE_HOME="$OPTOGRAM_HOME/cache/xdg"
export PATH="$OPTOGRAM_HOME/bin:$OPTOGRAM_HOME/runtime/venv/bin:$PATH"
mkdir -p "$OPTOGRAM_HOME/cache/temp"
if [ -x "$OPTOGRAM_HOME/runtime/venv/bin/python3" ]; then
    PY="$OPTOGRAM_HOME/runtime/venv/bin/python3"
else
    PY="$OPTOGRAM_HOME/runtime/venv/bin/python"
fi
exec "$PY" -m optogram.cli "$@"
LAUNCHER
    chmod 755 "$ROOT/optogram"

    # Collect OpenCode config directories requested for this run.
    local config_paths="" target_dir
    if [ "$USE_GLOBAL" -eq 1 ]; then
        target_dir="$REAL_HOME/.config/opencode"
        mkdir -p "$target_dir"
        config_paths="$target_dir/opencode.json"
    fi
    if [ -n "$OPENCODE_PROJECT" ]; then
        config_paths="$config_paths
$OPENCODE_PROJECT/opencode.json"
    fi

    local plugin_path="$ROOT/app/integrations/opencode" config_path
    local IFS_SAVE="$IFS"
    local new_configs=""
    IFS='
'
    for config_path in $config_paths; do
        IFS="$IFS_SAVE"
        [ -n "$config_path" ] || continue
        case "
$new_configs
" in *"
$config_path
"*) continue ;; esac
        target_dir="$(dirname "$config_path")"
        if [ -f "$target_dir/opencode.jsonc" ] && [ ! -f "$config_path" ]; then
            die "opencode.jsonc requires manual integration; add the output of 'optogram opencode-config' instead"
        fi
        "$python" - register "$config_path" "$ROOT" "$plugin_path" "$ROOT/backups" <<'PYEOF' || die "Could not update $config_path"
import json, os, shutil, sys, uuid

_, mode, config_path, root, plugin_path, backups = sys.argv[:6]
if os.path.exists(config_path):
    shutil.copy2(config_path, os.path.join(backups, "opencode-" + uuid.uuid4().hex + ".json"))
    with open(config_path, "r", encoding="utf-8-sig") as handle:
        config = json.load(handle)
    if not isinstance(config, dict):
        raise SystemExit("opencode.json must contain a JSON object")
else:
    config = {"$schema": "https://opencode.ai/config.json", "plugins": []}
plugins = config.get("plugins")
if not isinstance(plugins, list):
    plugins = [] if plugins is None else [plugins]

def owned(item):
    if not isinstance(item, dict):
        return False
    options = item.get("options")
    return item.get("package") == plugin_path or (isinstance(options, dict) and options.get("root") == root)

plugins = [item for item in plugins if not owned(item)]
plugins.append({"package": plugin_path, "options": {"root": root}})
config["plugins"] = plugins
tmp = config_path + ".optogram.tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    json.dump(config, handle, indent=2, ensure_ascii=False)
    handle.write("\n")
os.replace(tmp, config_path)
PYEOF
        new_configs="$new_configs
$config_path"
        IFS='
'
    done
    IFS="$IFS_SAVE"

    local summary_file="$ROOT/cache/temp/install-summary.json"
    local app_version=""
    app_version="$("$python" -m optogram.cli version 2>/dev/null | head -n 1 || true)"
    [ -n "$app_version" ] || app_version="0.1.0"
    "$python" - state "$state_path" "$ROOT" "$PROFILE" "$effective_whisper" "$app_version" "$new_configs" \
        "$source_type" "$source_local_path" "$source_repo" "$source_ref" "$source_commit" > "$summary_file" <<'PYEOF'
import datetime, json, os, sys

(
    _,
    mode,
    state_path,
    root,
    profile,
    whisper_model,
    app_version,
    new_configs,
    source_type,
    source_local_path,
    source_repo,
    source_ref,
    source_commit,
) = sys.argv[:13]
configs = []
harness_configs = {}
installed_at = None
if os.path.exists(state_path):
    try:
        with open(state_path, "r", encoding="utf-8-sig") as handle:
            previous = json.load(handle)
        configs = [c for c in previous.get("openCodeConfigs") or [] if isinstance(c, str)]
        if isinstance(previous.get("harnessConfigs"), dict):
            harness_configs = previous["harnessConfigs"]
        if isinstance(previous.get("installedAt"), str):
            installed_at = previous["installedAt"]
    except (OSError, ValueError):
        configs = []
for path in new_configs.splitlines():
    if path and path not in configs:
        configs.append(path)
now_iso = datetime.datetime.now().astimezone().isoformat()
source = {
    "type": source_type,
    "repo": source_repo or None,
    "ref": source_ref or None,
    "commit": source_commit or None,
}
if source_type == "local" and source_local_path:
    source["localPath"] = source_local_path
state = {
    "version": 2,
    "root": root,
    "profile": profile,
    "whisperModel": whisper_model,
    "appVersion": app_version,
    "source": source,
    "installedAt": installed_at or now_iso,
    "updatedAt": now_iso,
    "openCodeConfigs": configs,
    "harnessConfigs": harness_configs,
}
tmp = state_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    json.dump(state, handle, indent=2)
    handle.write("\n")
os.replace(tmp, state_path)
print(json.dumps({
    "installed": True,
    "root": root,
    "profile": profile,
    "whisperModel": whisper_model,
    "source": source,
    "launcher": os.path.join(root, "optogram"),
    "uninstall": "bash '" + os.path.join(root, "uninstall.sh") + "'",
    "openCodeConfigs": configs,
    "writableDataOutsideRoot": False,
}, indent=2))
PYEOF
    [ -s "$summary_file" ] || die "Could not write install state"

    local recorded_harnesses=0
    if [ "$had_existing_state" -eq 1 ] && "$python" -c \
        'import json, sys; s = json.load(open(sys.argv[1], encoding="utf-8-sig")); sys.exit(not (s.get("harnessConfigs") or s.get("openCodeConfigs")))' "$state_path"; then
        recorded_harnesses=1
    fi
    "$ROOT/optogram" paths >/dev/null || die "Runtime smoke test failed"
    if [ "$RECONFIGURE" -eq 1 ]; then
        if [ "$SKIP_DOCTOR" -eq 1 ]; then
            "$ROOT/optogram" reconfigure --profile "$PROFILE" --whisper-model "$effective_whisper" --skip-doctor >&2 || die "Reconfiguration failed"
        else
            "$ROOT/optogram" reconfigure --profile "$PROFILE" --whisper-model "$effective_whisper" >&2 || die "Reconfiguration failed"
        fi
    elif [ -n "$AGENTS" ]; then
        "$ROOT/optogram" setup --agent "$AGENTS" >&2 || die "Harness setup failed"
    elif [ "$recorded_harnesses" -eq 1 ]; then
        "$ROOT/optogram" setup --sync >&2 \
            || log "Warning: harness sync reported an error; run '$ROOT/optogram setup --sync' manually"
    elif [ "$ASSUME_YES" -eq 1 ]; then
        "$ROOT/optogram" setup --yes >&2 || die "Harness setup failed"
    elif [ "$remote_mode" -eq 1 ] && [ "$USE_GLOBAL" -eq 0 ] && [ -z "$OPENCODE_PROJECT" ]; then
        if [ -t 2 ] && [ -r /dev/tty ]; then
            "$ROOT/optogram" setup --whisper-model "$effective_whisper" </dev/tty >&2 \
                || log "Warning: interactive harness setup did not complete; run '$ROOT/optogram setup' manually"
        else
            "$ROOT/optogram" setup --yes >&2 \
                || log "Warning: automatic harness setup failed; run '$ROOT/optogram setup' manually"
        fi
    fi
    if [ "$SKIP_DOCTOR" -eq 0 ]; then
        "$ROOT/optogram" doctor --fix --whisper-model "$effective_whisper" >&2 || die "Portable dependency setup failed. Fix the reported network issue and rerun the installer; the existing root can be resumed safely."
    fi
    if [ "$KEEP_CACHE" -eq 0 ]; then
        "$uv" cache clean >/dev/null 2>&1 || log "Warning: uv cache clean failed"
        rm -rf "$ROOT"/cache/downloads/* 2>/dev/null || true
    fi

    cat "$summary_file"
    rm -f "$summary_file"
}

main
exit $?
