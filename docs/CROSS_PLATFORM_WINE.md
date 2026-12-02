# Running NSE MT5 Bridge on Any OS (Windows, Linux & macOS via Wine)

The official `MetaTrader5` C++ IPC library ships **Windows x64** (`win_amd64`) wheels only.
To let traders run on **any operating system** without maintaining separate workflows,
NSE MT5 Bridge supports **three first-class client modes**:

| Operating System / Setup | Execution Mode | Terminal IPC Backend | UI Mode |
| --- | --- | --- | --- |
| **Windows 10/11 (x64)** | Native `NSE-MT5-Bridge.exe` | Native `MetaTrader5` IPC (`native_ipc`) | Native desktop WebView or Browser |
| **Windows 11 ARM64** | Run the **x64** `.exe` under Windows x64 emulation | Native `MetaTrader5` IPC (`native_ipc`) | Native desktop WebView or Browser |
| **Linux (x64) / macOS (Intel or Apple Silicon + Rosetta/CrossOver/Whisky)** — **Option A (Recommended)** | Native Linux/macOS Bridge + Wine MT5 Worker | Transparent Wine JSON-RPC IPC proxy (`wine_proxy`) | Native/Browser Control Center |
| **Linux / macOS** — **Option B** | Run Windows `NSE-MT5-Bridge.exe` inside Wine | In-process `MetaTrader5` inside Wine (`wine_ipc`) | Auto-opens host browser (skips WebView2) |

---

## Option A — Native Linux / macOS Bridge + Wine MT5 Worker (Recommended)

In this mode, the FastAPI gateway, Control Center UI, Sync Engine, and Platform WebSocket channel run **natively** on Linux or macOS, while MT5 IPC calls execute inside a lightweight Windows Python worker running inside your Wine prefix (`nse_bridge.mt5.wine_worker`).

### 1. Prerequisites

- **Linux (Ubuntu/Debian):** `sudo apt install -y wine64 curl unzip`
- **macOS (Homebrew):** `brew install --cask --no-quarantine wine-stable` (or **CrossOver** / **Whisky**)

### 2. Run the Wine MT5 Bootstrap Script

```bash
bash scripts/wine/setup-wine-mt5.sh
```

This creates/uses a 64-bit Wine prefix (`$WINEPREFIX`, defaulting to `~/.mt5`), installs Windows x64 embeddable Python + `MetaTrader5`, and launches the official `mt5setup.exe` installer if MetaTrader 5 is not already present.

> Using CrossOver, Whisky, Bottles, or a custom prefix? Just set `NSE_WINEPREFIX=/path/to/prefix` (or configure **Wine prefix** on the Control Center **Settings** screen).

### 3. Log Into MetaTrader 5 & Enable Algo Trading

1. Start MT5 in your Wine prefix and sign in to your broker account (`File -> Login to Trade Account`).
2. Enable **Algo Trading** (`Ctrl+E`) and verify under `Tools -> Options -> Experts` that **Allow algorithmic trading** is checked and **Disable algorithmic trading via external Python API** is unchecked.

### 4. Start the Bridge

```bash
bash scripts/wine/run-bridge-wine.sh
```

Or run the native binary / `python3 run_bridge.py` directly — **MetaTrader** and **Settings** in the Control Center automatically display the **Runtime & Cross-OS / Wine** status card, discovered Wine terminals, and one-click terminal launch via Wine.

---

## Option B — Running `NSE-MT5-Bridge.exe` Directly Inside Wine

You can also install and launch the Windows x64 installer inside the same Wine prefix as MT5:

```bash
WINEPREFIX=~/.mt5 wine NSE-MT5-Bridge-Setup-*.exe
bash scripts/wine/run-bridge-wine.sh --wine
```

When running inside Wine:
- The Bridge automatically detects Wine (`is_running_under_wine()`).
- GUI `auto` mode skips Edge WebView2 (which often renders black or hangs in Wine) and opens the Control Center directly in your Linux/macOS browser.
- Secret storage tries Windows Credential Manager, then DPAPI, and falls back safely to a prefix-scoped Wine store (`secrets.wine.json`) only when inside Wine.

---

## Troubleshooting

- **`MT5_WINDOWS_REQUIRED` on Linux/macOS:** Either Wine is not installed yet or Windows Python + `MetaTrader5` has not been set up inside the Wine prefix. Run `scripts/wine/setup-wine-mt5.sh` or set `wine_prefix` / `wine_python_path` on **Settings**.
- **Check live host capabilities via API:** `GET /api/v1/mt5/environment` (also surfaced on the Control Center **MetaTrader** screen).
