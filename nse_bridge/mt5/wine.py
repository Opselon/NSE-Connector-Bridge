"""Cross-OS and Wine compatibility helpers + native-to-Wine MT5 IPC proxy.

Supports both client-side ways to run MetaTrader 5 on Linux / macOS:

1. **Bridge inside Wine**: Running the Windows x64 bridge executable or Windows
   Python directly inside Wine / CrossOver / Whisky. :func:`is_running_under_wine`
   lets GUI, browser fallback, and secret storage adapt automatically.
2. **Native Bridge + Wine MT5 Worker**: Running the native macOS/Linux bridge
   and bridging MT5 IPC transparently to a Windows Python + ``MetaTrader5``
   worker inside the host's Wine prefix (:class:`WineMt5Proxy`).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from ..config import BridgeSettings

#: Standard MT5 executable locations inside a Wine C: drive.
_WINE_TERMINAL_RELPATHS = (
    "drive_c/Program Files/MetaTrader 5/terminal64.exe",
    "drive_c/Program Files/MetaTrader 5/terminal.exe",
    "drive_c/Program Files (x86)/MetaTrader 5/terminal64.exe",
    "drive_c/Program Files (x86)/MetaTrader 5/terminal.exe",
)

#: Candidate Windows Python installs inside a Wine prefix.
_WINE_PYTHON_RELPATHS = (
    "drive_c/nse-wine-python/python.exe",
    "drive_c/Python313/python.exe",
    "drive_c/Python312/python.exe",
    "drive_c/Python311/python.exe",
    "drive_c/Program Files/Python313/python.exe",
    "drive_c/Program Files/Python312/python.exe",
    "drive_c/Program Files/Python311/python.exe",
)


class _AttrDict(dict):
    """Dict that also supports attribute lookup (``row['open']`` & ``row.open``)."""

    def __getattr__(self, item: str) -> Any:
        try:
            return self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc


def _hydrate_row(value: Any) -> Any:
    if isinstance(value, dict):
        return _AttrDict({k: _hydrate_row(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_hydrate_row(v) for v in value]
    return value


def is_running_under_wine() -> bool:
    """True when THIS Windows process is running inside Wine / CrossOver / Whisky."""
    if sys.platform != "win32":
        return False
    for key in ("WINELOADERNOEXEC", "WINEUSERNAME", "WINEPREFIX", "WINEESYNC", "WINEFSYNC"):
        if os.environ.get(key):
            return True
    try:
        import ctypes

        ntdll = ctypes.WinDLL("ntdll")
        return hasattr(ntdll, "wine_get_version")
    except Exception:  # noqa: BLE001
        return False


def find_wine_binary() -> str | None:
    """Return path to ``wine64`` / ``wine`` on macOS / Linux, else None."""
    if sys.platform == "win32":
        return None
    env_bin = os.environ.get("NSE_WINE_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("wine64", "wine"):
        hit = shutil.which(name)
        if hit:
            return hit
    for cand in (
        "/opt/homebrew/bin/wine",
        "/opt/homebrew/bin/wine64",
        "/usr/local/bin/wine",
        "/usr/local/bin/wine64",
        "/Applications/CrossOver.app/Contents/SharedSupport/CrossOver/bin/wine",
        "/Applications/Whisky.app/Contents/Resources/Libraries/Wine/bin/wine64",
    ):
        if Path(cand).is_file():
            return cand
    return None


def _add_prefix_if_valid(seen: dict[str, Path], raw: Path) -> None:
    if not raw.is_dir():
        return
    if not (raw / "drive_c").is_dir():
        return
    try:
        key = str(raw.resolve())
    except OSError:
        key = str(raw)
    if key not in seen:
        seen[key] = raw


def discover_wine_prefixes(explicit_prefix: str = "") -> list[Path]:
    """Enumerate Wine prefixes likely to host MetaTrader 5 on POSIX systems."""
    if sys.platform == "win32":
        return []
    seen: dict[str, Path] = {}
    for raw in (
        explicit_prefix,
        os.environ.get("NSE_WINEPREFIX", ""),
        os.environ.get("WINEPREFIX", ""),
    ):
        if raw and raw.strip():
            _add_prefix_if_valid(seen, Path(raw.strip()).expanduser())
    home = Path.home()
    for fixed in (
        home / ".mt5",
        home / ".wine",
        home / ".var/app/org.winehq.Wine/data/wine",
    ):
        _add_prefix_if_valid(seen, fixed)
    for bottle_root in (
        home / ".local/share/bottles/bottles",
        home / "Library/Application Support/CrossOver/Bottles",
        home / "Library/Containers/com.isaacmarovitz.Whisky/Bottles",
        home / "PlayOnMac's virtual drives",
        home / ".PlayOnLinux/wineprefix",
    ):
        if bottle_root.is_dir():
            try:
                for child in bottle_root.iterdir():
                    _add_prefix_if_valid(seen, child)
            except OSError:
                continue
    return list(seen.values())


def discover_wine_terminals(prefixes: list[Path] | None = None, *, explicit_prefix: str = "") -> list[str]:
    """Return host filesystem paths to MT5 executables inside Wine prefixes."""
    if sys.platform == "win32":
        return []
    found: list[str] = []
    for prefix in prefixes if prefixes is not None else discover_wine_prefixes(explicit_prefix):
        for rel in _WINE_TERMINAL_RELPATHS:
            cand = prefix / rel
            if cand.is_file():
                found.append(str(cand))
    return found


def wine_prefix_for_path(path: str) -> Path | None:
    """Resolve the enclosing Wine prefix for a host path inside ``drive_c``."""
    p = Path(path).expanduser()
    for parent in [p, *p.parents]:
        if parent.name == "drive_c" and parent.parent.is_dir():
            return parent.parent
    return None


def host_to_wine_path(prefix: Path, host_path: str) -> str:
    """Convert a POSIX path inside ``prefix/drive_c`` to a Windows ``C:\\...`` path."""
    drive_c = (prefix / "drive_c").resolve()
    try:
        rel = Path(host_path).resolve().relative_to(drive_c)
        return "C:\\" + str(rel).replace("/", "\\")
    except Exception:  # noqa: BLE001
        return host_path


def discover_wine_running_terminals() -> list[str]:
    """Best-effort detection of running ``terminal64.exe`` under Wine on Linux/macOS."""
    if sys.platform == "win32":
        return []
    ps_bin = shutil.which("ps")
    lines: list[str] = []
    if sys.platform.startswith("linux") and Path("/proc").is_dir():
        try:
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    raw = (entry / "cmdline").read_bytes()
                    lines.append(raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore"))
                except OSError:
                    continue
        except OSError:
            pass
    elif ps_bin:
        try:
            res = subprocess.run([ps_bin, "-axo", "args="], check=False, capture_output=True, text=True, timeout=2.0)  # nosec B603
            lines = res.stdout.splitlines()
        except Exception:  # noqa: BLE001
            lines = []
    matches: list[str] = []
    prefixes = discover_wine_prefixes()
    for line in lines:
        low = line.lower()
        if "terminal64.exe" not in low and "terminal.exe" not in low:
            continue
        for prefix in prefixes:
            for rel in _WINE_TERMINAL_RELPATHS:
                cand = prefix / rel
                win_sub = rel.replace("drive_c/", "").replace("/", "\\").lower()
                if ((cand.is_file() and str(cand).lower() in low) or win_sub in low) and str(cand) not in matches:
                    matches.append(str(cand))
    return matches


def _has_mt5_wheel(py_exe: Path) -> bool:
    """True when ``MetaTrader5`` package lives beside ``py_exe``."""
    base = py_exe.parent
    for sub in ("Lib/site-packages/MetaTrader5", "site-packages/MetaTrader5"):
        if (base / sub).is_dir():
            return True
    return False


def find_wine_python(
    *,
    explicit_prefix: str = "",
    explicit_python: str = "",
    require_mt5_pkg: bool = True,
) -> tuple[Path, Path] | None:
    """Find ``(wine_prefix, python_exe)`` capable of running ``wine_worker.py``."""
    if sys.platform == "win32":
        return None
    py_override = (explicit_python or os.environ.get("NSE_MT5_WINE_PYTHON", "")).strip()
    if py_override:
        py_path = Path(py_override).expanduser()
        if py_path.is_file():
            prefix = wine_prefix_for_path(str(py_path)) or (
                Path(explicit_prefix).expanduser() if explicit_prefix else Path.home() / ".wine"
            )
            return prefix, py_path
    for prefix in discover_wine_prefixes(explicit_prefix):
        for rel in _WINE_PYTHON_RELPATHS:
            cand = prefix / rel
            if cand.is_file() and (not require_mt5_pkg or _has_mt5_wheel(cand)):
                return prefix, cand
        # AppData per-user Python installs under drive_c/users/*/AppData/Local/Programs/Python
        users_dir = prefix / "drive_c/users"
        if users_dir.is_dir():
            try:
                for user_dir in users_dir.iterdir():
                    py_root = user_dir / "AppData/Local/Programs/Python"
                    if py_root.is_dir():
                        for ver_dir in sorted(py_root.iterdir(), reverse=True):
                            cand = ver_dir / "python.exe"
                            if cand.is_file() and (not require_mt5_pkg or _has_mt5_wheel(cand)):
                                return prefix, cand
            except OSError:
                continue
    return None


def wine_bridge_ready(settings: BridgeSettings | None = None) -> bool:
    """True on Linux/macOS when Wine AND a Wine Python + MetaTrader5 wheel exist."""
    if sys.platform == "win32":
        return False
    wine_bin = find_wine_binary()
    if not wine_bin:
        return False
    explicit_prefix = getattr(settings, "wine_prefix", "") if settings is not None else ""
    explicit_py = getattr(settings, "wine_python_path", "") if settings is not None else ""
    return find_wine_python(explicit_prefix=explicit_prefix, explicit_python=explicit_py) is not None


def detect_wine_environment(settings: BridgeSettings | None = None) -> dict[str, Any]:
    """Structured host OS + Wine runtime capabilities snapshot."""
    under_wine = is_running_under_wine()
    wine_bin = find_wine_binary()
    explicit_prefix = getattr(settings, "wine_prefix", "") if settings is not None else ""
    explicit_py = getattr(settings, "wine_python_path", "") if settings is not None else ""
    prefixes = [str(p) for p in discover_wine_prefixes(explicit_prefix)]
    py_match = find_wine_python(explicit_prefix=explicit_prefix, explicit_python=explicit_py)
    if sys.platform == "win32":
        mode = (
            "wine_hosted"
            if under_wine
            else ("native_windows_x64" if platform.machine() in ("AMD64", "x86_64") else "native_windows_arm64_core")
        )
    elif wine_bin and py_match is not None:
        mode = "posix_wine_bridge"
    elif wine_bin:
        mode = "posix_wine_no_python"
    else:
        mode = "posix_core_only"
    return {
        "os": sys.platform,
        "arch": platform.machine(),
        "running_under_wine": under_wine,
        "wine_binary": wine_bin,
        "wine_prefixes": prefixes,
        "wine_python": str(py_match[1]) if py_match is not None else None,
        "wine_python_prefix": str(py_match[0]) if py_match is not None else None,
        "wine_bridge_ready": bool(wine_bin and py_match is not None),
        "mode": mode,
    }


def _resolve_worker_script() -> Path:
    """Locate ``wine_worker.py`` in source checkouts or extract cleanly for frozen apps."""
    local = Path(__file__).with_name("wine_worker.py")
    if local.is_file():
        return local
    import inspect

    from . import wine_worker as _ww

    source = inspect.getsource(_ww)
    target = Path(tempfile.gettempdir()) / "nse_bridge_wine_worker.py"
    target.write_text(source, encoding="utf-8")
    return target


def _encode_arg(value: Any) -> Any:
    if isinstance(value, _dt.datetime):
        return {"__dt__": value.isoformat()}
    if isinstance(value, list):
        return [_encode_arg(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _encode_arg(v) for k, v in value.items()}
    return value


class WineMt5Proxy:
    """Drop-in ``MetaTrader5`` module proxy forwarding calls to Wine ``python.exe``."""

    def __init__(self, wine_bin: str, wine_prefix: Path, wine_python: Path) -> None:
        self._wine_bin = wine_bin
        self._wine_prefix = wine_prefix
        self._wine_python = wine_python
        self._proc: subprocess.Popen[str] | None = None
        self._io_lock = threading.Lock()
        self._constants: dict[str, int] = {}
        self._start_worker()

    def _start_worker(self) -> None:
        script_host = _resolve_worker_script()
        env = dict(os.environ)
        env["WINEPREFIX"] = str(self._wine_prefix)
        env.setdefault("WINEDEBUG", "-all")
        argv = [self._wine_bin, str(self._wine_python), "-u", str(script_host)]
        logger.info("[WINE_MT5] starting Wine worker (prefix={}, python={})", self._wine_prefix, self._wine_python)
        self._proc = subprocess.Popen(  # nosec B603
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        assert self._proc.stdout is not None
        banner = self._proc.stdout.readline()
        if not banner:
            stderr = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"Wine MT5 worker exited before ready banner: {stderr.strip()}")
        info = json.loads(banner)
        if not info.get("ready"):
            raise RuntimeError(str(info.get("error") or "Wine MT5 worker failed to import MetaTrader5"))
        self._constants = {str(k): int(v) for k, v in (info.get("constants") or {}).items()}
        for name, val in self._constants.items():
            setattr(self, name, val)

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        with self._io_lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start_worker()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            if method == "initialize" and "path" in kwargs and kwargs["path"]:
                kwargs["path"] = host_to_wine_path(self._wine_prefix, str(kwargs["path"]))
            payload = {"method": method, "args": [_encode_arg(a) for a in args], "kwargs": _encode_arg(kwargs)}
            self._proc.stdin.write(json.dumps(payload) + "\n")
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
            if not line:
                raise RuntimeError(f"Wine MT5 worker EOF during {method}")
            resp = json.loads(line)
            if not resp.get("ok"):
                raise RuntimeError(str(resp.get("error") or f"Wine MT5 {method} failed"))
            return _hydrate_row(resp.get("result"))

    def shutdown(self) -> bool:
        try:
            res = self._call("shutdown")
            return bool(res)
        except Exception:  # noqa: BLE001
            return False

    def __getattr__(self, name: str) -> Any:
        if name in self._constants:
            return self._constants[name]
        return lambda *args, **kwargs: self._call(name, *args, **kwargs)

    def close(self) -> None:
        with self._io_lock:
            proc, self._proc = self._proc, None
            if proc is not None:
                try:
                    if proc.stdin:
                        proc.stdin.write(json.dumps({"method": "__quit__"}) + "\n")
                        proc.stdin.flush()
                    proc.wait(timeout=3.0)
                except Exception:  # noqa: BLE001
                    proc.kill()
