#!/usr/bin/env bash
# Setup MetaTrader 5 + Windows Python + MetaTrader5 IPC wheel in a 64-bit Wine prefix.
# Works on Linux (x64) and macOS (Intel / Apple Silicon via Rosetta + Wine / CrossOver).
#
# After running this script once, EITHER:
#   1) Run the native Linux/macOS NSE Bridge (`NSE-Bridge` / `python run_bridge.py`) —
#      it automatically detects ~/.mt5 and attaches via WineMt5Proxy; OR
#   2) Run NSE-MT5-Bridge.exe directly under Wine via `scripts/wine/run-bridge-wine.sh`.

set -euo pipefail

WINEPREFIX="${NSE_WINEPREFIX:-${WINEPREFIX:-$HOME/.mt5}}"
export WINEPREFIX
export WINEARCH="win64"

WINE_BIN="${NSE_WINE_BIN:-$(command -v wine64 || command -v wine || true)}"
if [[ -z "$WINE_BIN" ]]; then
  echo "ERROR: wine / wine64 not found in PATH."
  echo "  Ubuntu/Debian: sudo apt update && sudo apt install -y wine64 wget"
  echo "  macOS (Homebrew): brew install --cask --no-quarantine wine-stable"
  exit 1
fi

PY_VER="${WINE_PYTHON_VERSION:-3.12.8}"
PY_URL="https://www.python.org/ftp/python/${PY_VER}/python-${PY_VER}-embed-amd64.zip"
GET_PIP_URL="https://bootstrap.pypa.io/get-pip.py"
MT5_URL="https://download.mql5.com/cdn/web/metaquotes.ltd/mt5/mt5setup.exe"

PREFIX_WIN_PY="$WINEPREFIX/drive_c/nse-wine-python"
WORKDIR="${TMPDIR:-/tmp}/nse-wine-setup-$$"
mkdir -p "$WORKDIR" "$WINEPREFIX" "$PREFIX_WIN_PY"
trap 'rm -rf "$WORKDIR"' EXIT

echo "[1/4] Initializing 64-bit Wine prefix at: $WINEPREFIX"
WINEDEBUG=-all "$WINE_BIN" wineboot --init || true
WINEDEBUG=-all "$WINE_BIN" reg add "HKCU\\Software\\Wine" /v Version /t REG_SZ /d win10 /f >/dev/null 2>&1 || true

if [[ ! -f "$PREFIX_WIN_PY/python.exe" ]]; then
  echo "[2/4] Downloading Windows x64 embeddable Python $PY_VER into Wine prefix..."
  curl -fsSL "$PY_URL" -o "$WORKDIR/python-embed.zip"
  unzip -q -o "$WORKDIR/python-embed.zip" -d "$PREFIX_WIN_PY"
  # Enable site-packages in embeddable Python ._pth file
  PTH_FILE=$(find "$PREFIX_WIN_PY" -maxdepth 1 -name 'python*._pth' | head -n 1)
  if [[ -n "$PTH_FILE" ]]; then
    sed -i.bak 's/^#import site/import site/' "$PTH_FILE"
    rm -f "${PTH_FILE}.bak"
  fi
  curl -fsSL "$GET_PIP_URL" -o "$WORKDIR/get-pip.py"
  WINEDEBUG=-all "$WINE_BIN" "$PREFIX_WIN_PY/python.exe" "$WORKDIR/get-pip.py" --no-warn-script-location
else
  echo "[2/4] Windows Python already present at $PREFIX_WIN_PY/python.exe"
fi

echo "[3/4] Installing MetaTrader5 + numpy inside Wine Python..."
WINEDEBUG=-all "$WINE_BIN" "$PREFIX_WIN_PY/python.exe" -m pip install --upgrade --no-warn-script-location MetaTrader5 numpy

MT5_EXE="$WINEPREFIX/drive_c/Program Files/MetaTrader 5/terminal64.exe"
if [[ ! -f "$MT5_EXE" ]]; then
  echo "[4/4] Downloading MetaTrader 5 installer (mt5setup.exe)..."
  curl -fsSL "$MT5_URL" -o "$WORKDIR/mt5setup.exe"
  echo "Launching MT5 installer inside Wine — finish the wizard and log into your trading account."
  "$WINE_BIN" "$WORKDIR/mt5setup.exe" || true
else
  echo "[4/4] MetaTrader 5 already installed at: $MT5_EXE"
fi

echo ""
echo "Setup complete!"
echo "  WINEPREFIX       : $WINEPREFIX"
echo "  Wine Python      : $PREFIX_WIN_PY/python.exe"
echo "  MT5 Executable   : $MT5_EXE"
echo ""
echo "Next:"
echo "  1. Start MetaTrader 5 & log into your broker account (Tools -> Options -> Experts -> Allow Algo Trading)."
echo "  2. Start the Bridge normally (`python run_bridge.py` or `./scripts/wine/run-bridge-wine.sh`)."
