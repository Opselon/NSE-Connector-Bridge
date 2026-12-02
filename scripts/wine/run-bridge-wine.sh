#!/usr/bin/env bash
# Launch NSE MT5 Bridge on Linux / macOS with Wine MT5 integration.
#
# Modes:
#   --native (default): Run native host Python / NSE-Bridge binary and attach to
#                       MT5 inside Wine automatically via WineMt5Proxy.
#   --wine            : Run a Windows NSE-MT5-Bridge.exe directly inside Wine
#                       with browser UI (skips WinForms/WebView2 cleanly).

set -euo pipefail

MODE="native"
BRIDGE_EXE=""
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --native) MODE="native"; shift ;;
    --wine) MODE="wine"; shift ;;
    --exe) BRIDGE_EXE="$2"; shift 2 ;;
    *) EXTRA_ARGS+=("$1"); shift ;;
  esac
done

WINEPREFIX="${NSE_WINEPREFIX:-${WINEPREFIX:-$HOME/.mt5}}"
export WINEPREFIX

if [[ "$MODE" == "wine" ]]; then
  WINE_BIN="${NSE_WINE_BIN:-$(command -v wine64 || command -v wine || true)}"
  if [[ -z "$WINE_BIN" ]]; then
    echo "ERROR: wine / wine64 not found."
    exit 1
  fi
  if [[ -z "$BRIDGE_EXE" ]]; then
    BRIDGE_EXE="$WINEPREFIX/drive_c/Program Files/NSE MT5 Bridge/NSE-MT5-Bridge.exe"
  fi
  if [[ ! -f "$BRIDGE_EXE" ]]; then
    echo "ERROR: Bridge exe not found at: $BRIDGE_EXE (pass --exe /path/to/NSE-MT5-Bridge.exe)"
    exit 1
  fi
  echo "Starting NSE-MT5-Bridge.exe under Wine (WINEPREFIX=$WINEPREFIX)..."
  exec "$WINE_BIN" "$BRIDGE_EXE" --gui browser "${EXTRA_ARGS[@]}"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
export NSE_BRIDGE_WINE_PREFIX="$WINEPREFIX"

if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
  exec "$REPO_ROOT/.venv/bin/python" "$REPO_ROOT/run_bridge.py" "${EXTRA_ARGS[@]}"
elif command -v NSE-MT5-Bridge >/dev/null 2>&1; then
  exec NSE-MT5-Bridge "${EXTRA_ARGS[@]}"
else
  exec python3 "$REPO_ROOT/run_bridge.py" "${EXTRA_ARGS[@]}"
fi
