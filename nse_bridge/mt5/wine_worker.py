"""JSON-RPC stdin/stdout worker executed inside Wine's Windows Python.

Runs inside the same Wine prefix as MetaTrader 5 so the official Windows
``MetaTrader5`` C++ IPC wheel attaches directly to ``terminal64.exe``,
bridging requests cleanly from a native macOS/Linux host process.
"""

from __future__ import annotations

import datetime as _dt
import json
import sys
from typing import Any


def _encode_dt(value: Any) -> Any:
    if isinstance(value, dict) and value.get("__dt__") is not None:
        return _dt.datetime.fromisoformat(str(value["__dt__"]))
    return value


def _serialize(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_serialize(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _serialize(v) for k, v in value.items()}
    # numpy structured arrays / scalars from copy_rates_* / copy_ticks_*
    if hasattr(value, "dtype") and getattr(value.dtype, "names", None):
        names = list(value.dtype.names)
        if hasattr(value, "ndim") and value.ndim == 0:
            return {n: _serialize(value[n]) for n in names}
        return [{n: _serialize(row[n]) for n in names} for row in value]
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:  # noqa: BLE001, S110 — best-effort numpy scalar extraction
            pass
    if hasattr(value, "_asdict"):
        return {str(k): _serialize(v) for k, v in value._asdict().items()}
    if hasattr(value, "__dict__"):
        return {str(k): _serialize(v) for k, v in vars(value).items() if not str(k).startswith("_")}
    return str(value)


def main() -> int:
    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found,import-untyped]
    except Exception as exc:  # noqa: BLE001
        sys.stdout.write(json.dumps({"ready": False, "error": f"MetaTrader5 import failed: {exc}"}) + "\n")
        sys.stdout.flush()
        return 1

    consts = {name: getattr(mt5, name) for name in dir(mt5) if name.isupper() and isinstance(getattr(mt5, name), int)}
    sys.stdout.write(json.dumps({"ready": True, "constants": consts}) + "\n")
    sys.stdout.flush()

    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            req = json.loads(text)
            method = str(req["method"])
            if method == "__quit__":
                try:
                    mt5.shutdown()
                except Exception:  # noqa: BLE001, S110 — best-effort shutdown on worker exit
                    pass
                sys.stdout.write(json.dumps({"ok": True, "result": True}) + "\n")
                sys.stdout.flush()
                return 0
            fn = getattr(mt5, method, None)
            if fn is None:
                raise AttributeError(f"Unknown MetaTrader5 method: {method}")
            if not callable(fn):
                raise TypeError(f"MetaTrader5.{method} is not callable")
            args = [_encode_dt(a) for a in req.get("args", [])]
            kwargs = {str(k): _encode_dt(v) for k, v in req.get("kwargs", {}).items()}
            res = fn(*args, **kwargs)
            sys.stdout.write(json.dumps({"ok": True, "result": _serialize(res)}) + "\n")
        except Exception as exc:  # noqa: BLE001
            sys.stdout.write(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
