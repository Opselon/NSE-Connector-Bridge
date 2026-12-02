#!/usr/bin/env bash
# NSE MT5 Bridge — direct GitHub Releases installer for Linux (x64 & arm64).
#
# Installs (or upgrades) the Bridge from the official GitHub Releases of
# Opselon/NSE-Connector-Bridge. No Python, no Node.js, no package manager.
#
# One-line bootstrap (Linux):
#   curl -fsSL https://raw.githubusercontent.com/Opselon/NSE-Connector-Bridge/main/scripts/install.sh | bash
#
# With automatic Wine + MT5 + MetaTrader5 setup (Linux x64 trading):
#   curl -fsSL https://raw.githubusercontent.com/Opselon/NSE-Connector-Bridge/main/scripts/install.sh | bash -s -- --with-wine
#
# Options:
#   --channel Stable|Prerelease   Release channel (default: Stable)
#   --version <ver>               Install a specific release tag/version (e.g. 1.4.1 or v1.4.1)
#   --install-dir <path>          Install location (default: ~/.local/share/nse-bridge)
#   --bin-dir <path>              Symlink location (default: ~/.local/bin)
#   --with-wine                   Also bootstrap Wine MT5 + Windows Python + MetaTrader5 (x64)
#   --force                       Reinstall even when the requested version matches
#   --verify-only                 Download + verify checksums only; install nothing

set -euo pipefail

REPO_OWNER="Opselon"
REPO_NAME="NSE-Connector-Bridge"
CHANNEL="Stable"
VERSION=""
INSTALL_DIR="${NSE_BRIDGE_INSTALL_DIR:-$HOME/.local/share/nse-bridge}"
BIN_DIR="${NSE_BRIDGE_BIN_DIR:-$HOME/.local/bin}"
WITH_WINE=0
FORCE=0
VERIFY_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --channel) CHANNEL="$2"; shift 2 ;;
    --version) VERSION="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --bin-dir) BIN_DIR="$2"; shift 2 ;;
    --with-wine) WITH_WINE=1; shift ;;
    --force) FORCE=1; shift ;;
    --verify-only) VERIFY_ONLY=1; shift ;;
    -h|--help)
      sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

OS_RAW="$(uname -s)"
ARCH_RAW="$(uname -m)"
if [[ "$OS_RAW" != "Linux" ]]; then
  echo "ERROR: install.sh is for Linux hosts (detected: $OS_RAW)." >&2
  echo "  Windows: use scripts/install.ps1 | macOS: see docs/INSTALLATION.md" >&2
  exit 2
fi
case "$ARCH_RAW" in
  x86_64|amd64) ARCH_SLUG="linux-x64" ;;
  aarch64|arm64) ARCH_SLUG="linux-arm64" ;;
  *) echo "ERROR: unsupported Linux architecture: $ARCH_RAW" >&2; exit 2 ;;
esac

for cmd in curl tar sha256sum; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: required command '$cmd' not found." >&2
    exit 1
  fi
done

echo "==> Resolving $REPO_OWNER/$REPO_NAME release ($CHANNEL, $ARCH_SLUG)..."
API_HEADERS=(-H "Accept: application/vnd.github+json" -H "User-Agent: nse-bridge-installer")

if [[ -n "$VERSION" ]]; then
  TAG="${VERSION#v}"
  TAG="v$TAG"
  RELEASE_JSON="$(curl -fsSL "${API_HEADERS[@]}" "https://api.github.com/repos/$REPO_OWNER/$REPO_NAME/releases/tags/$TAG")" || {
    echo "ERROR: failed to fetch release $TAG from GitHub." >&2; exit 3;
  }
elif [[ "$CHANNEL" == "Stable" ]]; then
  RELEASE_JSON="$(curl -fsSL "${API_HEADERS[@]}" "https://api.github.com/repos/$REPO_OWNER/$REPO_NAME/releases/latest")" || {
    echo "ERROR: failed to fetch latest stable release from GitHub." >&2; exit 3;
  }
else
  RELEASES_JSON="$(curl -fsSL "${API_HEADERS[@]}" "https://api.github.com/repos/$REPO_OWNER/$REPO_NAME/releases?per_page=10")" || {
    echo "ERROR: failed to fetch prereleases from GitHub." >&2; exit 3;
  }
  RELEASE_JSON="$(printf '%s' "$RELEASES_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps(d[0]))' 2>/dev/null || true)"
  if [[ -z "$RELEASE_JSON" ]]; then
    echo "ERROR: no prerelease found (python3 required for prerelease selection)." >&2; exit 3;
  fi
fi

PARSED="$(printf '%s' "$RELEASE_JSON" | python3 -c '
import json, sys
rel = json.load(sys.stdin)
tag = rel.get("tag_name", "")
assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
tar_name = next((n for n in assets if n.endswith("-" + sys.argv[1] + ".tar.gz")), "")
print(tag)
print(tar_name)
print(assets.get(tar_name, ""))
print(assets.get(tar_name + ".sha256", ""))
print(assets.get("release-manifest.json", ""))
' "$ARCH_SLUG" 2>/dev/null || true)"

REL_TAG="$(printf '%s\n' "$PARSED" | sed -n '1p')"
TAR_NAME="$(printf '%s\n' "$PARSED" | sed -n '2p')"
TAR_URL="$(printf '%s\n' "$PARSED" | sed -n '3p')"
SHA_URL="$(printf '%s\n' "$PARSED" | sed -n '4p')"
MANIFEST_URL="$(printf '%s\n' "$PARSED" | sed -n '5p')"

if [[ -z "$TAR_NAME" || -z "$TAR_URL" ]]; then
  echo "ERROR: release $REL_TAG does not contain an artifact matching *-${ARCH_SLUG}.tar.gz" >&2
  exit 4
fi

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

echo "==> Downloading $TAR_NAME ($REL_TAG)..."
curl -fsSL "$TAR_URL" -o "$WORKDIR/$TAR_NAME"
EXPECTED_SHA=""
if [[ -n "$SHA_URL" ]]; then
  curl -fsSL "$SHA_URL" -o "$WORKDIR/$TAR_NAME.sha256"
  EXPECTED_SHA="$(awk '{print tolower($1)}' "$WORKDIR/$TAR_NAME.sha256" | head -n 1)"
fi
ACTUAL_SHA="$(sha256sum "$WORKDIR/$TAR_NAME" | awk '{print tolower($1)}')"

if [[ -n "$MANIFEST_URL" ]]; then
  curl -fsSL "$MANIFEST_URL" -o "$WORKDIR/release-manifest.json"
  MANIFEST_SHA="$(python3 -c '
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
files = m.get("files", {})
if isinstance(files, dict):
    entry = files.get(sys.argv[2], {})
else:
    entry = next((f for f in files if f.get("name") == sys.argv[2]), {})
print((entry.get("sha256") or "").lower())
' "$WORKDIR/release-manifest.json" "$TAR_NAME" 2>/dev/null || true)"
  if [[ -n "$MANIFEST_SHA" && "$MANIFEST_SHA" != "$ACTUAL_SHA" ]]; then
    echo "ERROR: SHA-256 mismatch vs release-manifest.json ($ACTUAL_SHA != $MANIFEST_SHA)" >&2
    exit 5
  fi
fi

if [[ -n "$EXPECTED_SHA" && "$EXPECTED_SHA" != "$ACTUAL_SHA" ]]; then
  echo "ERROR: SHA-256 mismatch vs .sha256 sidecar ($ACTUAL_SHA != $EXPECTED_SHA)" >&2
  exit 5
fi
echo "==> Verified SHA-256: $ACTUAL_SHA"

if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  echo "==> Verification complete (--verify-only); no files installed."
  exit 0
fi

STAMP_FILE="$INSTALL_DIR/.installed-version"
if [[ "$FORCE" -eq 0 && -f "$STAMP_FILE" && "$(cat "$STAMP_FILE")" == "$REL_TAG" && -x "$INSTALL_DIR/NSE-MT5-Bridge" ]]; then
  echo "==> NSE MT5 Bridge $REL_TAG is already installed at $INSTALL_DIR (use --force to reinstall)."
else
  mkdir -p "$INSTALL_DIR" "$BIN_DIR"
  tar -xzf "$WORKDIR/$TAR_NAME" -C "$WORKDIR"
  FOUND_BIN="$(find "$WORKDIR" -maxdepth 3 -type f \( -name "NSE-MT5-Bridge" -o -name "nse-mt5-bridge" \) | head -n 1)"
  if [[ -z "$FOUND_BIN" ]]; then
    echo "ERROR: NSE-MT5-Bridge executable missing inside $TAR_NAME" >&2
    exit 4
  fi
  install -m 0755 "$FOUND_BIN" "$INSTALL_DIR/NSE-MT5-Bridge"
  printf '%s' "$REL_TAG" > "$STAMP_FILE"
  ln -sf "$INSTALL_DIR/NSE-MT5-Bridge" "$BIN_DIR/nse-mt5-bridge"
  echo "==> Installed: $INSTALL_DIR/NSE-MT5-Bridge (linked at $BIN_DIR/nse-mt5-bridge)"
fi

if [[ "$WITH_WINE" -eq 1 ]]; then
  echo "==> Running Wine MT5 setup (--with-wine)..."
  WINE_SETUP="$WORKDIR/setup-wine-mt5.sh"
  curl -fsSL "https://raw.githubusercontent.com/Opselon/NSE-Connector-Bridge/main/scripts/wine/setup-wine-mt5.sh" -o "$WINE_SETUP"
  chmod +x "$WINE_SETUP"
  bash "$WINE_SETUP"
fi

echo ""
echo "Done! Run the Bridge with:"
echo "  $BIN_DIR/nse-mt5-bridge"
