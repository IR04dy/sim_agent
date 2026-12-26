"""What the engine has to keep secret: stored credentials of targets, and its key to the simulation Marsad.

One file in the engine's data folder. Each value is encrypted by Windows for this account on this machine
(DPAPI), so a copy of the file opens nowhere else. A value goes into the request it is for and nowhere else:
not into a document, a compiled plan, a log, the store or an answer of the interface.
"""

import base64
import ctypes
import json
import os
import sys
import threading
import time
from pathlib import Path

if sys.platform == "win32":
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]

    def _call(function, raw: bytes) -> bytes:
        given, out = _Blob(len(raw), ctypes.create_string_buffer(raw, len(raw))), _Blob()
        if not function(ctypes.byref(given), None, None, None, None, 1, ctypes.byref(out)):      # 1: never show a window
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(out.data, out.size)
        finally:
            ctypes.windll.kernel32.LocalFree(ctypes.cast(out.data, ctypes.c_void_p))

    _crypt = ctypes.WinDLL("crypt32", use_last_error=True)

    def seal(text: str) -> str:
        return base64.b64encode(_call(_crypt.CryptProtectData, text.encode("utf-8"))).decode("ascii")

    def unseal(text: str) -> str:
        return _call(_crypt.CryptUnprotectData, base64.b64decode(text)).decode("utf-8")
else:
    def seal(text: str) -> str:
        raise OSError("Secrets are kept only on Windows.")

    unseal = seal


class Vault:
    def __init__(self, home: str | Path):
        self._path, self._lock = Path(home) / "secrets.json", threading.Lock()

    def _read(self) -> dict:
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def _write(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        part = self._path.with_suffix(".part")
        part.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(part, self._path)

    def put(self, name: str, about: dict, secret: str, actor: str) -> None:
        with self._lock:
            data = self._read()
            data[name] = {"about": about, "secret": seal(secret), "by": actor, "at": time.time()}
            self._write(data)

    def drop(self, name: str) -> bool:
        with self._lock:
            data = self._read()
            found = data.pop(name, None) is not None
            if found:
                self._write(data)
            return found

    def about(self, name: str) -> dict | None:
        """Everything but the secret."""
        entry = self._read().get(name)
        return {**entry["about"], "by": entry["by"], "at": entry["at"]} if entry else None

    def names(self, prefix: str) -> list[str]:
        return sorted(n for n in self._read() if n.startswith(prefix))

    def secret(self, name: str) -> str | None:
        """None when there is none, or when this account cannot open it: then it has to be typed again."""
        entry = self._read().get(name)
        try:
            return unseal(entry["secret"]) if entry else None
        except (OSError, ValueError):
            return None
