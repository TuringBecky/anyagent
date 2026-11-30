#!/usr/bin/env bash
set -euo pipefail

# Quick installer for btw-memory (zero pip / zero venv required, Python 3.11+ stdlib only).
# Usage:
#   ./scripts/install.sh                                      # Install btw-memory into ~/.local/bin
#   ./scripts/install.sh --link                               # Dev mode: symlink current checkout
#   ./scripts/install.sh --workspace /path/to/repo --hosts pi,agy,traecli
#   ./scripts/install.sh --global --hosts pi,agy,traecli
#   curl -fsSL https://raw.githubusercontent.com/turingbecky/btw-memory/main/scripts/install.sh | bash

PREFIX="${BTW_MEMORY_PREFIX:-$HOME/.local/bin}"
INSTALL_DIR="${BTW_MEMORY_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/btw-memory}"
DEFAULT_REPO="turingbecky/btw-memory"
REPO=""
REF="main"
LINK_MODE=0
DRY_RUN=0
WORKSPACE=""
GLOBAL_SETUP=0
HOSTS=""

usage() {
  cat <<'EOF'
btw-memory quick installer

Options:
  --prefix DIR         Directory for the `btw-memory` (and `memctl`) symlinks (default: ~/.local/bin)
  --install-dir DIR    Install directory for source files (default: ~/.local/share/btw-memory)
  --link               Symlink directly from the local checkout instead of copying
  --repo OWNER/REPO    Download branch/tag tarball from GitHub (default for curl installs: turingbecky/btw-memory)
  --ref REF            Git branch or tag to download with --repo (default: main)
  --workspace DIR      Also bootstrap a workspace (.btw-memory/ + adapters) after installing
  --global             Also bootstrap global user-level adapters (~/.btw-memory/) after installing
  --hosts LIST         Comma-separated hosts for bootstrap (default when --workspace/--global: pi,agy,traecli)
  --dry-run            Preview planned actions without modifying files
  -h, --help           Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --link) LINK_MODE=1; shift ;;
    --repo) REPO="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --workspace) WORKSPACE="$2"; shift 2 ;;
    --global) GLOBAL_SETUP=1; shift ;;
    --hosts) HOSTS="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# 1. Verify Python >= 3.11 and SQLite FTS5 trigram
PYTHON_BIN=""
for cand in python3 python3.13 python3.12 python3.11; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; assert sys.version_info >= (3, 11)' >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v "$cand")"
      break
    fi
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "Error: Python 3.11+ is required." >&2
  exit 1
fi

"$PYTHON_BIN" -c '
import sqlite3, sys
try:
    con = sqlite3.connect(":memory:")
    con.execute("CREATE VIRTUAL TABLE _t USING fts5(body, tokenize=\"trigram\")")
    con.close()
except Exception as exc:
    sys.stderr.write(f"Error: SQLite FTS5 trigram support is required: {exc}\n")
    sys.exit(1)
'

# 2. Detect local checkout vs remote tarball
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
LOCAL_ROOT=""
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/../bin/btw-memory" ] && [ -d "$SCRIPT_DIR/../src/btw_memory" ]; then
  LOCAL_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
fi

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] python:      $PYTHON_BIN"
  echo "[dry-run] prefix:      $PREFIX/btw-memory (+ alias $PREFIX/memctl)"
  if [ "$LINK_MODE" -eq 1 ] && [ -n "$LOCAL_ROOT" ]; then
    echo "[dry-run] mode:        symlink -> $LOCAL_ROOT/bin/btw-memory"
  elif [ -n "$LOCAL_ROOT" ] && [ -z "$REPO" ]; then
    echo "[dry-run] mode:        copy $LOCAL_ROOT -> $INSTALL_DIR"
  else
    echo "[dry-run] mode:        download https://github.com/${REPO:-$DEFAULT_REPO}/archive/${REF}.tar.gz -> $INSTALL_DIR"
  fi
  if [ -n "$WORKSPACE" ]; then
    echo "[dry-run] post-setup:  btw-memory setup --workspace $WORKSPACE --hosts ${HOSTS:-pi,agy,traecli} --apply"
  elif [ "$GLOBAL_SETUP" -eq 1 ]; then
    echo "[dry-run] post-setup:  btw-memory setup --global --hosts ${HOSTS:-pi,agy,traecli} --apply"
  fi
  exit 0
fi

mkdir -p "$PREFIX"

if [ "$LINK_MODE" -eq 1 ]; then
  if [ -z "$LOCAL_ROOT" ]; then
    echo "Error: --link requires running scripts/install.sh from a local btw-memory checkout." >&2
    exit 1
  fi
  TARGET_BIN="$LOCAL_ROOT/bin/btw-memory"
  chmod +x "$TARGET_BIN"
  ln -sf "$TARGET_BIN" "$PREFIX/btw-memory"
  ln -sf "$TARGET_BIN" "$PREFIX/memctl"
  echo "Linked $PREFIX/btw-memory -> $TARGET_BIN"
elif [ -n "$LOCAL_ROOT" ] && [ -z "$REPO" ]; then
  rm -rf "$INSTALL_DIR.tmp"
  mkdir -p "$INSTALL_DIR.tmp"
  cp -R "$LOCAL_ROOT/bin" "$LOCAL_ROOT/src" "$LOCAL_ROOT/pyproject.toml" "$INSTALL_DIR.tmp/"
  [ -f "$LOCAL_ROOT/LICENSE" ] && cp "$LOCAL_ROOT/LICENSE" "$INSTALL_DIR.tmp/"
  chmod +x "$INSTALL_DIR.tmp/bin/btw-memory"
  rm -rf "$INSTALL_DIR"
  mv "$INSTALL_DIR.tmp" "$INSTALL_DIR"
  ln -sf "$INSTALL_DIR/bin/btw-memory" "$PREFIX/btw-memory"
  ln -sf "$INSTALL_DIR/bin/btw-memory" "$PREFIX/memctl"
  echo "Installed btw-memory to $INSTALL_DIR and linked $PREFIX/btw-memory"
else
  REMOTE_REPO="${REPO:-$DEFAULT_REPO}"
  TMP_DIR="$(mktemp -d)"
  trap 'rm -rf "$TMP_DIR"' EXIT
  TAR_URL="https://github.com/${REMOTE_REPO}/archive/${REF}.tar.gz"
  echo "Downloading $TAR_URL ..."
  curl -fsSL "$TAR_URL" -o "$TMP_DIR/src.tar.gz"
  tar -xzf "$TMP_DIR/src.tar.gz" -C "$TMP_DIR"
  EXTRACTED="$(find "$TMP_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [ -z "$EXTRACTED" ] || [ ! -d "$EXTRACTED/src/btw_memory" ]; then
    echo "Error: unexpected archive layout from $TAR_URL" >&2
    exit 1
  fi
  rm -rf "$INSTALL_DIR.tmp"
  mkdir -p "$INSTALL_DIR.tmp"
  cp -R "$EXTRACTED/bin" "$EXTRACTED/src" "$EXTRACTED/pyproject.toml" "$INSTALL_DIR.tmp/"
  [ -f "$EXTRACTED/LICENSE" ] && cp "$EXTRACTED/LICENSE" "$INSTALL_DIR.tmp/"
  chmod +x "$INSTALL_DIR.tmp/bin/btw-memory"
  rm -rf "$INSTALL_DIR"
  mv "$INSTALL_DIR.tmp" "$INSTALL_DIR"
  ln -sf "$INSTALL_DIR/bin/btw-memory" "$PREFIX/btw-memory"
  ln -sf "$INSTALL_DIR/bin/btw-memory" "$PREFIX/memctl"
  echo "Installed btw-memory ($REMOTE_REPO@$REF) to $INSTALL_DIR and linked $PREFIX/btw-memory"
fi

# 3. Optional one-shot workspace or global setup
if [ -n "$WORKSPACE" ]; then
  "$PREFIX/btw-memory" setup --workspace "$WORKSPACE" --hosts "${HOSTS:-pi,agy,traecli}" --apply
elif [ "$GLOBAL_SETUP" -eq 1 ]; then
  "$PREFIX/btw-memory" setup --global --hosts "${HOSTS:-pi,agy,traecli}" --apply
fi

# 4. PATH guidance
case ":$PATH:" in
  *":$PREFIX:"*) ;;
  *)
    echo ""
    echo "Note: $PREFIX is not currently in your PATH. Add this to your shell profile (~/.zshrc or ~/.bashrc):"
    echo "  export PATH=\"$PREFIX:\$PATH\""
    ;;
esac

echo ""
echo "Done! Verify with: $PREFIX/btw-memory --version"
