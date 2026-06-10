"""
np50ctl daemon.

Holds the libusb claim, pings every 2s to stay in software mode, drives fan
curves, and answers JSON-over-Unix-socket requests from the CLI.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from typing import Optional

from .curve import Curve, available_sensors
from .protocol import (
    CoolingMode,
    FanPort,
    LedChannel,
    NP50Protocol,
    Telemetry,
)
from .usb_io import (
    NP50Error,
    NP50USB,
)

logger = logging.getLogger("np50ctl.daemon")

# Firmware reverts after 5s of silence; ping at 2s to leave plenty of margin.
KEEPALIVE_INTERVAL_S: float = 2.0
TELEMETRY_CACHE_TTL_S: float = 2.5
CURVE_INTERVAL_S: float = 3.0


def default_state_path() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "np50ctl", "state.json")


def default_socket_path() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and os.path.isdir(runtime):
        return os.path.join(runtime, "np50ctl.sock")
    return f"/tmp/np50ctl-{os.getuid()}.sock"


_PORT_MAP = {
    "1": FanPort.NEXUS_1,
    "2": FanPort.NEXUS_2,
    "3": FanPort.NEXUS_3,
    "legacy": FanPort.LEGACY_4PIN,
}
_LED_CHANNEL_MAP = {
    "1": LedChannel.LOGO_AND_PORT_1,
    "2": LedChannel.PORT_2,
    "3": LedChannel.PORT_3,
}


class NP50Daemon:
    """Owns the USB session; serializes all access with `_usb_lock`."""

    def __init__(self, state_path: Optional[str] = None) -> None:
        self._proto = NP50Protocol()
        self._usb: Optional[NP50USB] = None
        self._usb_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._cached_telemetry: Optional[tuple[float, Telemetry]] = None
        self._state_path = state_path or default_state_path()
        # state.json mirror. Manual fan and curve for the same port/device
        # are mutually exclusive — whichever was set last wins.
        self._state: dict = {"fans": {}, "rgb": {}, "curves": {}}
        self._state_lock = threading.Lock()
        # Last applied PWM per curve, used for hysteresis (min_pwm_delta).
        self._curve_last: dict[str, dict] = {}
        self._disconnected_at: Optional[float] = None
        self._reconnect_logged: bool = False

    # ------- lifecycle -------

    def open(self) -> None:
        """Load state and try the first connect. Missing device is fine — the
        keep-alive loop will retry."""
        self._load_state()
        with self._usb_lock:
            try:
                self._open_locked()
            except NP50Error as e:
                self._disconnected_at = time.monotonic()
                logger.warning("Initial connect failed (%s); will keep trying.", e)
                self._reconnect_logged = True

    def _open_locked(self) -> None:
        """Claim, assert software mode, replay state. Caller holds usb_lock."""
        assert self._usb is None
        usb = NP50USB().open()
        try:
            usb.write(self._proto.build_set_cooling_mode_payload(CoolingMode.SOFTWARE))
            self._usb = usb
            self._refresh_telemetry_locked()
            self._replay_state_locked()
        except Exception:
            # Roll back the half-open so the next attempt starts clean.
            try:
                usb.close()
            except Exception:
                pass
            self._usb = None
            raise

        if self._disconnected_at is not None:
            elapsed = time.monotonic() - self._disconnected_at
            logger.info("Reconnected to NP50 after %.1fs offline.", elapsed)
        else:
            logger.info("NP50 claimed; software mode asserted.")
        self._disconnected_at = None
        self._reconnect_logged = False

    def _drop_locked(self, reason: str) -> None:
        """Close USB and flag disconnect. Caller holds usb_lock."""
        if self._usb is None:
            return
        try:
            self._usb.close()
        except Exception as e:
            logger.debug("Ignored close error during drop: %s", e)
        self._usb = None
        self._disconnected_at = time.monotonic()
        # Wipe hysteresis so the next tick re-applies fresh values.
        self._curve_last.clear()
        logger.warning("Device dropped: %s. Will retry on next keep-alive tick.",
                       reason)

    def close(self) -> None:
        self._stop_event.set()
        with self._usb_lock:
            if self._usb is not None:
                try:
                    self._usb.close()
                except Exception as e:
                    logger.debug("Ignored close error on shutdown: %s", e)
                self._usb = None
        logger.info("NP50 released.")

    def stop(self) -> None:
        self._stop_event.set()

    # ------- background workers -------

    def keepalive_forever(self) -> None:
        """Ping every interval; reconnect when needed."""
        while not self._stop_event.wait(KEEPALIVE_INTERVAL_S):
            try:
                with self._usb_lock:
                    if self._usb is None:
                        try:
                            self._open_locked()
                        except NP50Error as e:
                            # Log the first failure, then go quiet.
                            if not self._reconnect_logged:
                                logger.warning(
                                    "Cannot reach NP50 (%s); will retry silently.", e
                                )
                                self._reconnect_logged = True
                            continue
                    try:
                        self._refresh_telemetry_locked()
                    except NP50Error as e:
                        self._drop_locked(f"keep-alive failed: {e}")
            except Exception as e:
                logger.exception("keep-alive tick crashed: %s", e)

    def curve_worker_forever(self) -> None:
        # Small initial delay so startup logs settle before the first tick.
        if self._stop_event.wait(1.0):
            return
        while not self._stop_event.is_set():
            try:
                self._curve_tick()
            except Exception as e:
                logger.exception("curve worker tick crashed: %s", e)
            if self._stop_event.wait(CURVE_INTERVAL_S):
                return

    def _curve_tick(self) -> None:
        with self._state_lock:
            curve_dicts = list(self._state["curves"].values())
        if not curve_dicts:
            return
        # Skip silently while disconnected — keep-alive owns the reconnect logs.
        if self._usb is None:
            return
        readings = available_sensors()
        for raw in curve_dicts:
            try:
                curve = Curve.from_dict(raw)
            except (KeyError, ValueError) as e:
                logger.warning("Skipping malformed curve %s: %s", raw, e)
                continue
            temp = curve.aggregate_temp(readings)
            if temp is None:
                logger.warning(
                    "Curve %s:%d has no readable sensors (configured: %s)",
                    curve.port, curve.device, curve.sensors,
                )
                continue
            target = curve.target_pwm(temp)
            key = f"{curve.port}:{curve.device}"
            last = self._curve_last.get(key)
            if last is not None and abs(target - last["pwm"]) < curve.min_pwm_delta:
                continue
            try:
                with self._usb_lock:
                    if self._usb is None:
                        return
                    self._apply_fan_pwm_locked(curve.port, curve.device, target)
            except NP50Error as e:
                # Bad state — drop and let keep-alive recover.
                with self._usb_lock:
                    self._drop_locked(f"curve apply failed: {e}")
                return
            self._curve_last[key] = {
                "pwm": target,
                "temp": round(temp, 2),
                "at": time.monotonic(),
            }
            logger.info("curve %s → %d%% (temp=%.1f°C)", key, target, temp)

    def _refresh_telemetry_locked(self) -> Telemetry:
        assert self._usb is not None
        self._usb.write(self._proto.build_get_info_payload())
        raw = self._usb.read(64)
        telemetry = self._proto.parse_get_info_response(raw)
        self._cached_telemetry = (time.monotonic(), telemetry)
        return telemetry

    # ------- state persistence -------

    def _load_state(self) -> None:
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except FileNotFoundError:
            logger.info("No state file at %s; starting fresh.", self._state_path)
            return
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Could not load state from %s: %s", self._state_path, e)
            return
        # Defensive: accept missing top-level keys, ignore unknown ones.
        with self._state_lock:
            self._state = {
                "fans": dict(loaded.get("fans") or {}),
                "rgb": dict(loaded.get("rgb") or {}),
                "curves": dict(loaded.get("curves") or {}),
            }
        logger.info(
            "Loaded state: %d fan(s), %d rgb channel(s), %d curve(s).",
            len(self._state["fans"]), len(self._state["rgb"]),
            len(self._state["curves"]),
        )

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._state_path), exist_ok=True)
            tmp = self._state_path + ".tmp"
            with self._state_lock:
                payload = json.dumps(self._state, indent=2)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, self._state_path)
        except OSError as e:
            logger.warning("Could not persist state to %s: %s", self._state_path, e)

    def _replay_state_locked(self) -> None:
        """Re-send each saved fan/RGB. Curves are picked up by the worker tick."""
        assert self._usb is not None
        with self._state_lock:
            fans = list(self._state["fans"].values())
            rgbs = list(self._state["rgb"].values())
        for entry in fans:
            try:
                port = _PORT_MAP[str(entry["port"]).lower()]
                payload = self._proto.build_fan_pwm_payload(
                    port, int(entry["speed"]),
                    nexus_device_index=int(entry.get("device", 1)),
                )
                self._usb.write(payload)
                logger.info("Replayed fan port=%s device=%s speed=%s",
                            entry.get("port"), entry.get("device", 1),
                            entry.get("speed"))
            except (KeyError, ValueError, NP50Error) as e:
                logger.warning("Skipping bad fan entry %s: %s", entry, e)
        for entry in rgbs:
            try:
                channel = _LED_CHANNEL_MAP[str(entry["channel"])]
                payload = self._proto.build_solid_color_payload(
                    channel, int(entry["count"]),
                    int(entry["r"]), int(entry["g"]), int(entry["b"]),
                )
                self._usb.write(payload)
                logger.info("Replayed rgb ch=%s count=%s color=#%02X%02X%02X",
                            entry.get("channel"), entry.get("count"),
                            int(entry["r"]), int(entry["g"]), int(entry["b"]))
            except (KeyError, ValueError, NP50Error) as e:
                logger.warning("Skipping bad rgb entry %s: %s", entry, e)

    # ------- request dispatch -------

    def handle(self, request: dict) -> dict:
        cmd = request.get("cmd")
        args = request.get("args") or {}
        try:
            handler = self._HANDLERS[cmd]
        except KeyError:
            return {"ok": False, "error": f"unknown cmd: {cmd!r}"}
        try:
            result = handler(self, args)
        except (ValueError, KeyError) as e:
            logger.warning("bad args for %s: %s", cmd, e)
            return {"ok": False, "error": f"bad args: {e}"}
        except NP50Error as e:
            logger.error("usb error during %s: %s", cmd, e)
            return {"ok": False, "error": f"usb: {e}"}
        # Don't log pings — CLI status checks would spam the journal.
        if cmd != "ping":
            logger.info("handled %s args=%s", cmd, args)
        return {"ok": True, "result": result}

    def _h_ping(self, args: dict) -> dict:
        return {"pong": True}

    def _require_connected_locked(self) -> None:
        if self._usb is None:
            raise NP50Error("device not connected (will reconnect when replugged)")

    def _h_init(self, args: dict) -> dict:
        with self._usb_lock:
            self._require_connected_locked()
            self._usb.write(self._proto.build_set_cooling_mode_payload(
                CoolingMode.SOFTWARE
            ))
            telemetry = self._refresh_telemetry_locked()
        return {"telemetry": telemetry.as_dict()}

    def _apply_fan_pwm_locked(self, port_key: str, device: int, speed: int) -> None:
        """Caller holds usb_lock. Shared by `fan_set` and the curve worker."""
        assert self._usb is not None
        self._usb.write(self._proto.build_set_cooling_mode_payload(
            CoolingMode.SOFTWARE
        ))
        self._usb.write(self._proto.build_fan_pwm_payload(
            _PORT_MAP[port_key], speed, nexus_device_index=device,
        ))

    def _h_fan_set(self, args: dict) -> dict:
        port_key = str(args["port"]).lower()
        if port_key not in _PORT_MAP:
            raise ValueError(f"port must be one of {list(_PORT_MAP)}")
        speed = int(args["speed"])
        device = int(args.get("device", 1))
        with self._usb_lock:
            self._require_connected_locked()
            self._apply_fan_pwm_locked(port_key, device, speed)
        with self._state_lock:
            key = f"{port_key}:{device}"
            # Manual fan_set wins over any curve on the same port/device.
            curve_dropped = self._state["curves"].pop(key, None) is not None
            self._curve_last.pop(key, None)
            self._state["fans"][key] = {
                "port": port_key, "device": device, "speed": speed,
            }
        self._save_state()
        return {"port": port_key, "device": device, "speed": speed,
                "curve_dropped": curve_dropped}

    def _h_rgb_set(self, args: dict) -> dict:
        channel_key = str(args["channel"])
        if channel_key not in _LED_CHANNEL_MAP:
            raise ValueError(f"channel must be one of {list(_LED_CHANNEL_MAP)}")
        count = int(args["count"])
        r = int(args["r"]); g = int(args["g"]); b = int(args["b"])
        payload = self._proto.build_solid_color_payload(
            _LED_CHANNEL_MAP[channel_key], count, r, g, b,
        )
        with self._usb_lock:
            self._require_connected_locked()
            self._usb.write(self._proto.build_set_cooling_mode_payload(
                CoolingMode.SOFTWARE
            ))
            self._usb.write(payload)
        with self._state_lock:
            self._state["rgb"][channel_key] = {
                "channel": channel_key, "count": count,
                "r": r, "g": g, "b": b,
            }
        self._save_state()
        return {"channel": channel_key, "count": count,
                "color": f"#{r:02X}{g:02X}{b:02X}", "bytes": len(payload)}

    def _h_curve_set(self, args: dict) -> dict:
        curve = Curve.from_dict(args)
        if curve.port not in _PORT_MAP:
            raise ValueError(f"port must be one of {list(_PORT_MAP)}")
        key = f"{curve.port}:{curve.device}"
        with self._state_lock:
            self._state["curves"][key] = curve.to_dict()
            # Curve wins over any manual fan_set on the same port/device.
            fan_dropped = self._state["fans"].pop(key, None) is not None
            self._curve_last.pop(key, None)
        self._save_state()
        return {"curve": curve.to_dict(), "fan_dropped": fan_dropped}

    def _h_curve_clear(self, args: dict) -> dict:
        port_key = str(args["port"]).lower()
        if port_key not in _PORT_MAP:
            raise ValueError(f"port must be one of {list(_PORT_MAP)}")
        device = int(args.get("device", 1))
        key = f"{port_key}:{device}"
        with self._state_lock:
            removed = self._state["curves"].pop(key, None)
            self._curve_last.pop(key, None)
        if removed is not None:
            self._save_state()
        return {"removed": removed is not None, "curve": removed}

    def _h_curve_list(self, args: dict) -> dict:
        with self._state_lock:
            curves = list(self._state["curves"].values())
            last = dict(self._curve_last)
        enriched = []
        for c in curves:
            key = f"{c['port']}:{c['device']}"
            enriched.append({**c, "last": last.get(key)})
        return {"curves": enriched}

    def _h_sensors(self, args: dict) -> dict:
        return {"sensors": available_sensors()}

    def _h_overview(self, args: dict) -> dict:
        """One-shot snapshot for the monitor TUI."""
        with self._state_lock:
            fans = {k: dict(v) for k, v in self._state["fans"].items()}
            curves = [dict(c) for c in self._state["curves"].values()]
            last = dict(self._curve_last)
        telemetry: Optional[dict] = None
        if self._cached_telemetry is not None:
            telemetry = self._cached_telemetry[1].as_dict()
        enriched = []
        for c in curves:
            key = f"{c['port']}:{c['device']}"
            enriched.append({**c, "last": last.get(key)})
        return {
            "connected": self._usb is not None,
            "disconnected_at": self._disconnected_at,
            "sensors": available_sensors(),
            "fans": fans,
            "curves": enriched,
            "telemetry": telemetry,
        }

    def _h_status(self, args: dict) -> dict:
        now = time.monotonic()
        if self._cached_telemetry is not None:
            captured_at, telemetry = self._cached_telemetry
            if now - captured_at < TELEMETRY_CACHE_TTL_S:
                return {
                    "telemetry": telemetry.as_dict(),
                    "cached": True,
                    "connected": self._usb is not None,
                }
        with self._usb_lock:
            self._require_connected_locked()
            telemetry = self._refresh_telemetry_locked()
        return {"telemetry": telemetry.as_dict(), "cached": False,
                "connected": True}

    _HANDLERS = {
        "ping":         _h_ping,
        "init":         _h_init,
        "fan_set":      _h_fan_set,
        "rgb_set":      _h_rgb_set,
        "status":       _h_status,
        "curve_set":    _h_curve_set,
        "curve_clear":  _h_curve_clear,
        "curve_list":   _h_curve_list,
        "sensors":      _h_sensors,
        "overview":     _h_overview,
    }


# ------- socket server -------

class _RequestHandler(socketserver.StreamRequestHandler):
    """One request per connection: read a line, write a line, hang up."""

    daemon: NP50Daemon

    def handle(self) -> None:
        try:
            line = self.rfile.readline()
            if not line:
                return
            try:
                request = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                response = {"ok": False, "error": f"bad json: {e}"}
            else:
                response = self.daemon.handle(request)
            self.wfile.write((json.dumps(response) + "\n").encode("utf-8"))
            self.wfile.flush()
        except BrokenPipeError:
            pass


class _ThreadingUnixServer(socketserver.ThreadingMixIn,
                          socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, path: str, np50_daemon: NP50Daemon):
        # Subclass per-instance so the daemon reference is bound on the handler.
        class _Bound(_RequestHandler):
            daemon = np50_daemon
        super().__init__(path, _Bound)


def _is_stale_socket(path: str) -> bool:
    if not os.path.exists(path):
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.2)
        probe.connect(path)
        probe.close()
        return False
    except (ConnectionRefusedError, FileNotFoundError, socket.timeout, OSError):
        return True


def run(socket_path: Optional[str] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    path = socket_path or default_socket_path()

    if _is_stale_socket(path):
        logger.info("Removing stale socket at %s", path)
        try:
            os.unlink(path)
        except OSError as e:
            logger.error("Could not remove stale socket: %s", e)
            return 1
    elif os.path.exists(path):
        logger.error("Socket %s is already in use — another daemon is running.", path)
        return 1

    np50 = NP50Daemon()
    np50.open()

    server = _ThreadingUnixServer(path, np50)
    # Owner-only — nobody else gets to control your fans.
    os.chmod(path, 0o600)
    logger.info("Listening on %s", path)

    keepalive = threading.Thread(
        target=np50.keepalive_forever, name="np50-keepalive", daemon=True,
    )
    keepalive.start()
    curve_worker = threading.Thread(
        target=np50.curve_worker_forever, name="np50-curves", daemon=True,
    )
    curve_worker.start()

    def _shutdown(signum, _frame) -> None:
        logger.info("Caught signal %d, shutting down.", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        server.serve_forever()
    finally:
        np50.close()
        try:
            os.unlink(path)
        except OSError:
            pass
        logger.info("Daemon stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
