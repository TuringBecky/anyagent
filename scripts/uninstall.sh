#!/usr/bin/env bash
set -euo pipefail

# Quick uninstaller for btw-memory.
# Removes `btw-memory` (+ `memctl` alias) and install dir, and optionally tears down host adapters.
# Preserves all SQLite memory databases by default unless --purge-data is passed.

PREFIX="${BTW_MEMORY_PREFIX:-$HOME/.local/bin}"
INSTALL_DIR="${BTW_MEMORY_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/btw-memory}"
WORKSPACE=""
GLOBAL_TEARDOWN=0
HOSTS="pi,agy,traecli"
PURGE_DATA=0
DRY_RUN=0

usage() {
  cat <<'EOF'
btw-memory quick uninstaller

Options:
  --prefix DIR         Directory containing `btw-memory` symlinks (default: ~/.local/bin)
  --install-dir DIR    Install directory to remove (default: ~/.local/share/btw-memory)
  --workspace DIR      Also remove workspace adapters from DIR before uninstalling btw-memory
  --global             Also remove global Pi/Agy/TRAE CLI adapters before uninstalling btw-memory
  --hosts LIST         Comma-separated hosts to remove with --workspace/--global (default: pi,agy,traecli)
  --purge-data         Also delete SQLite state.db (off by default; memory data is preserved)
  --dry-run            Preview planned removals without modifying files
  -h, --help           Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --workspace) WORKSPACE="$2"; shift 2 ;;
    --global) GLOBAL_TEARDOWN=1; shift ;;
    --hosts) HOSTS="$2"; shift 2 ;;
    --purge-data) PURGE_DATA=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

CLI_CMD=""
if [ -x "$PREFIX/btw-memory" ]; then
  CLI_CMD="$PREFIX/btw-memory"
elif command -v btw-memory >/dev/null 2>&1; then
  CLI_CMD="$(command -v btw-memory)"
fi

TEAR_FLAGS=(--hosts "$HOSTS")
[ "$PURGE_DATA" -eq 1 ] && TEAR_FLAGS+=(--purge-db)
if [ "$DRY_RUN" -eq 1 ]; then
  TEAR_FLAGS+=(--dry-run)
else
  TEAR_FLAGS+=(--apply)
fi

if [ -n "$CLI_CMD" ]; then
  if [ -n "$WORKSPACE" ]; then
    "$CLI_CMD" teardown --workspace "$WORKSPACE" "${TEAR_FLAGS[@]}"
  elif [ "$GLOBAL_TEARDOWN" -eq 1 ]; then
    "$CLI_CMD" teardown --global "${TEAR_FLAGS[@]}"
  fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
  for name in btw-memory memctl; do
    if [ -e "$PREFIX/$name" ] || [ -L "$PREFIX/$name" ]; then
      echo "[dry-run] remove $PREFIX/$name"
    fi
  done
  [ -d "$INSTALL_DIR" ] && echo "[dry-run] remove $INSTALL_DIR" || true
  if [ "$PURGE_DATA" -eq 1 ]; then
    echo "[dry-run] purge data requested (--purge-data)"
  else
    echo "[dry-run] memory databases preserved (pass --purge-data to delete)"
  fi
  exit 0
fi

for name in btw-memory memctl; do
  if [ -e "$PREFIX/$name" ] || [ -L "$PREFIX/$name" ]; then
    rm -f "$PREFIX/$name"
    echo "Removed $PREFIX/$name"
  fi
done

if [ -d "$INSTALL_DIR" ]; then
  rm -rf "$INSTALL_DIR"
  echo "Removed $INSTALL_DIR"
fi

if [ "$PURGE_DATA" -eq 1 ]; then
  echo "Uninstalled btw-memory (purged requested database)."
else
  echo "Uninstalled btw-memory (existing .btw-memory/state.db files were preserved)."
fi
