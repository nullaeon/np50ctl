"""
Client for the np50ctl daemon.

One connection per call: the daemon's handler reads a JSON line, writes a
JSON line, then closes. `try_connect` does a ping to confirm reachability.
"""

from __future__ import annotations

import json
import socket
from typing import Any, Optional


class DaemonError(Exception):
    pass


class DaemonClient:
    def __init__(self, path: str, timeout_s: float = 2.0) -> None:
        self._path = path
        self._timeout_s = timeout_s

    def call(self, cmd: str, **args: Any) -> dict:
        request = {"cmd": cmd, "args": args}
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self._timeout_s)
        try:
            try:
                sock.connect(self._path)
            except (FileNotFoundError, ConnectionRefusedError, OSError) as e:
                raise DaemonError(f"connect: {e}") from e

            rfile = sock.makefile("rb")
            wfile = sock.makefile("wb")
            try:
                try:
                    wfile.write((json.dumps(request) + "\n").encode("utf-8"))
                    wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError) as e:
                    raise DaemonError(f"send: {e}") from e

                line = rfile.readline()
                if not line:
                    raise DaemonError("daemon closed connection before responding")
                try:
                    response = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    raise DaemonError(f"bad response: {e}") from e
            finally:
                rfile.close()
                wfile.close()
        finally:
            sock.close()

        if not response.get("ok"):
            raise DaemonError(response.get("error") or "unknown daemon error")
        return response.get("result") or {}

    def close(self) -> None:
        pass

    def __enter__(self) -> "DaemonClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def try_connect(path: str, timeout_s: float = 0.3) -> Optional[DaemonClient]:
    """Connected client if the daemon answers a ping, else None."""
    probe = DaemonClient(path, timeout_s=timeout_s)
    try:
        probe.call("ping")
    except DaemonError:
        return None
    return probe
