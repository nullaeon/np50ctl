"""
np50ctl CLI.

Commands go through the daemon when it's running; otherwise they fall back
to one-shot direct USB (controller reverts to hardware fallback ~5s later).
"""

from __future__ import annotations

import json
import logging
import time
from typing import Optional

import typer

from . import daemon as np50_daemon
from .client import DaemonClient, DaemonError, try_connect
from .curve import Curve, available_sensors, parse_points, parse_range, render_chart
from .protocol import (
    CoolingMode,
    FanPort,
    LedChannel,
    NP50Protocol,
)
from .usb_io import (
    NP50NotFoundError,
    NP50PermissionError,
    NP50TransferError,
    NP50USB,
)

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Control the HYTE NP50 Nexus Portal fan/RGB controller over raw libusb.",
)
fan_app = typer.Typer(help="Fan control commands.")
rgb_app = typer.Typer(help="RGB lighting commands.")
daemon_app = typer.Typer(help="Run the long-running NP50 daemon.")
curve_app = typer.Typer(help="Temperature-based fan curves (requires daemon).")
app.add_typer(fan_app, name="fan")
app.add_typer(rgb_app, name="rgb")
app.add_typer(daemon_app, name="daemon")
app.add_typer(curve_app, name="curve")

logger = logging.getLogger("np50ctl")


def _configure_logging(verbose: bool) -> None:
    # force=True so basicConfig wins even if something else already grabbed root.
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        force=True,
    )


@app.callback()
def _root(
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Emit DEBUG-level logs (USB byte traces)."
    ),
) -> None:
    _configure_logging(verbose)


def _direct(action) -> None:
    """`action(dev, proto)` against a freshly-opened USB session."""
    try:
        with NP50USB() as dev:
            action(dev, NP50Protocol())
    except NP50NotFoundError as e:
        logger.error("%s", e)
        raise typer.Exit(code=2)
    except NP50PermissionError as e:
        logger.error("%s", e)
        raise typer.Exit(code=13)
    except NP50TransferError as e:
        logger.error("USB transfer failed: %s", e)
        raise typer.Exit(code=1)


def _via_daemon(client_action) -> bool:
    """True if the call went through; False if no daemon is reachable."""
    client = try_connect(np50_daemon.default_socket_path())
    if client is None:
        return False
    try:
        with client:
            client_action(client)
    except DaemonError as e:
        logger.error("daemon: %s", e)
        raise typer.Exit(code=1)
    except Exception as e:
        logger.exception("unexpected daemon-path failure: %s", e)
        raise typer.Exit(code=1)
    return True


def _ensure_software_mode(dev: NP50USB, proto: NP50Protocol) -> None:
    dev.write(proto.build_set_cooling_mode_payload(CoolingMode.SOFTWARE))


@app.command("init")
def cmd_init() -> None:
    """Switch the NP50 into software-controlled mode."""
    def via_client(c: DaemonClient) -> None:
        result = c.call("init")
        logger.info("Daemon re-asserted software mode (mode=%s).",
                    result.get("telemetry", {}).get("mode", "?"))

    if _via_daemon(via_client):
        return

    def via_direct(dev: NP50USB, proto: NP50Protocol) -> None:
        _ensure_software_mode(dev, proto)
        dev.write(proto.build_get_info_payload())
        _ = dev.read(64)
        logger.info("NP50 is now in Software mode (will revert in ~5s without daemon).")

    _direct(via_direct)


_PORT_MAP = {
    "1": FanPort.NEXUS_1,
    "2": FanPort.NEXUS_2,
    "3": FanPort.NEXUS_3,
    "legacy": FanPort.LEGACY_4PIN,
}


@fan_app.command("set")
def cmd_fan_set(
    port: str = typer.Option(..., "--port",
                             help="Fan port: 1, 2, 3, or legacy."),
    speed: int = typer.Option(..., "--speed", min=0, max=100,
                              help="PWM duty cycle, 0..100."),
    device: int = typer.Option(
        1, "--device", min=1,
        help="Nexus device index on the channel (ignored for --port legacy).",
    ),
) -> None:
    """Set a fan port to a fixed PWM duty cycle."""
    port_key = port.lower()
    if port_key not in _PORT_MAP:
        raise typer.BadParameter(f"--port must be one of: {', '.join(_PORT_MAP)}")
    fan_port = _PORT_MAP[port_key]

    def via_client(c: DaemonClient) -> None:
        c.call("fan_set", port=port_key, speed=speed, device=device)
        logger.info("Fan port=%s device=%d set to %d%% (via daemon).",
                    port_key, device, speed)

    if _via_daemon(via_client):
        return

    def via_direct(dev: NP50USB, proto: NP50Protocol) -> None:
        _ensure_software_mode(dev, proto)
        dev.write(proto.build_fan_pwm_payload(fan_port, speed,
                                              nexus_device_index=device))
        logger.info("Fan port=%s device=%d set to %d%%.",
                    port_key, device, speed)

    _direct(via_direct)


_LED_CHANNEL_MAP = {
    "1": LedChannel.LOGO_AND_PORT_1,
    "2": LedChannel.PORT_2,
    "3": LedChannel.PORT_3,
}


@rgb_app.command("set")
def cmd_rgb_set(
    color: str = typer.Option(..., "--color",
                              help="Hex colour, e.g. #FF8800 or FF8800."),
    channel: str = typer.Option(..., "--channel",
                                help="LED channel: 1, 2, or 3."),
    count: int = typer.Option(
        ..., "--count", min=1, max=249,
        help="Number of LEDs to write on this channel.",
    ),
) -> None:
    """Fill a channel with a single static colour."""
    if channel not in _LED_CHANNEL_MAP:
        raise typer.BadParameter("--channel must be 1, 2, or 3")
    led_channel = _LED_CHANNEL_MAP[channel]
    try:
        r, g, b = NP50Protocol.parse_hex_color(color)
    except ValueError as e:
        raise typer.BadParameter(str(e))

    def via_client(c: DaemonClient) -> None:
        c.call("rgb_set", channel=channel, count=count, r=r, g=g, b=b)
        logger.info("LED ch%s × %d → #%02X%02X%02X (via daemon).",
                    channel, count, r, g, b)

    if _via_daemon(via_client):
        return

    def via_direct(dev: NP50USB, proto: NP50Protocol) -> None:
        _ensure_software_mode(dev, proto)
        payload = proto.build_solid_color_payload(led_channel, count, r, g, b)
        dev.write(payload)
        logger.info("LED ch%s × %d → #%02X%02X%02X (%d bytes).",
                    channel, count, r, g, b, len(payload))

    _direct(via_direct)


def _render_status(captured: dict, json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps(captured, indent=2))
        return
    typer.echo(f"Mode        : {captured['mode']}")
    typer.echo(f"Warning     : {captured['warning']}")
    typer.echo(f"Legacy fan  : {captured['fan_rpm']:>6} RPM")
    typer.echo(f"Temp ADC    : {captured['temperature_raw']:>6}"
               f" (≈ {captured['temperature_voltage']:.3f} V)")
    typer.echo(f"Noise raw   : {captured['noise_raw']:>6}")


@app.command("status")
def cmd_status(
    json_output: bool = typer.Option(
        False, "--json", help="Emit telemetry as JSON instead of a human table."
    ),
) -> None:
    """Read one telemetry frame (Get NP50 Info)."""
    captured: dict = {}

    def via_client(c: DaemonClient) -> None:
        result = c.call("status")
        captured.update(result.get("telemetry", {}))
        if result.get("cached"):
            logger.debug("Telemetry served from daemon cache.")

    if _via_daemon(via_client):
        _render_status(captured, json_output)
        return

    def via_direct(dev: NP50USB, proto: NP50Protocol) -> None:
        dev.write(proto.build_get_info_payload())
        raw = dev.read(64)
        captured.update(proto.parse_get_info_response(raw).as_dict())

    _direct(via_direct)
    _render_status(captured, json_output)


@app.command("monitor")
def cmd_monitor(
    interval: float = typer.Option(
        1.0, "--interval", min=0.5, max=60.0,
        help="Refresh interval in seconds.",
    ),
    once: bool = typer.Option(
        False, "--once", help="Print one snapshot and exit instead of refreshing.",
    ),
) -> None:
    """Live dashboard: sensors, fan ports, and curve activity. Ctrl-C to quit."""
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table

    console = Console()
    socket_path = np50_daemon.default_socket_path()

    def fetch() -> Optional[dict]:
        client = try_connect(socket_path)
        if client is None:
            return None
        try:
            return client.call("overview")
        except DaemonError as e:
            return {"_error": str(e)}

    def render(data: Optional[dict]):
        if data is None:
            return Panel(
                "[bold red]Daemon not reachable[/]\n"
                "Start it with: [cyan]systemctl --user start np50ctl[/]",
                title="np50ctl monitor", border_style="red",
            )
        if "_error" in data:
            return Panel(f"[red]{data['_error']}[/]", title="np50ctl monitor")

        connected = data.get("connected", False)
        tele = data.get("telemetry") or {}
        mode = tele.get("mode", "?")
        warning = tele.get("warning", "?")
        rpm = tele.get("fan_rpm", 0)
        adc = tele.get("temperature_raw")
        volts = tele.get("temperature_voltage")

        if connected:
            head = f"[green]CONNECTED[/]   mode=[bold]{mode}[/]   warning={warning}"
        else:
            head = "[red]DISCONNECTED[/]   (waiting for the device — replug or restart)"
        header = Panel(head, title=f"HYTE NP50 — refresh {interval:.1f}s")

        sensors_t = Table(title="Sensors", expand=True, show_lines=False)
        sensors_t.add_column("Sensor")
        sensors_t.add_column("°C", justify="right")
        for name, value in sorted((data.get("sensors") or {}).items()):
            sensors_t.add_row(name, f"{value:.1f}")

        ports_t = Table(title="Fan Ports", expand=True, show_lines=False)
        ports_t.add_column("port:dev")
        ports_t.add_column("driver")
        ports_t.add_column("PWM", justify="right")
        ports_t.add_column("source")

        fans = data.get("fans") or {}
        curves = data.get("curves") or []
        seen = set()
        for c in curves:
            key = f"{c['port']}:{c['device']}"
            seen.add(key)
            last = c.get("last")
            pwm = f"{last['pwm']}%" if last else "—"
            srcs = ",".join(c.get("sensors", []))
            agg = c.get("aggregate", "max")
            src = f"{agg}({srcs})" + (f" @ {last['temp']:.1f}°C" if last else "")
            ports_t.add_row(key, "curve", pwm, src)
        for key, f in fans.items():
            if key in seen:
                continue
            ports_t.add_row(key, "manual", f"{f.get('speed', '?')}%", "—")
        if not curves and not fans:
            ports_t.add_row("—", "(nothing configured)", "—", "—")

        ctl_line = f"Legacy fan: [bold]{rpm}[/] RPM"
        if adc is not None and volts is not None:
            ctl_line += f"     Temp ADC: {adc} (≈ {volts:.2f} V)"
        controller = Panel(ctl_line, title="Controller")

        return Group(header, sensors_t, ports_t, controller)

    if once:
        console.print(render(fetch()))
        return

    try:
        with Live(render(fetch()), console=console,
                  refresh_per_second=max(1.0, 1.0 / interval),
                  screen=False) as live:
            while True:
                time.sleep(interval)
                live.update(render(fetch()))
    except KeyboardInterrupt:
        pass


@app.command("sensors")
def cmd_sensors(
    json_output: bool = typer.Option(False, "--json", help="Emit as JSON."),
) -> None:
    """List temperature sensors visible to the curve engine."""
    captured: dict = {}

    def via_client(c: DaemonClient) -> None:
        captured.update(c.call("sensors").get("sensors") or {})

    if not _via_daemon(via_client):
        # Daemon down — read locally; the curve engine sees the same set.
        captured.update(available_sensors())

    if json_output:
        typer.echo(json.dumps(captured, indent=2))
        return
    if not captured:
        typer.echo("(no sensors visible — install lm-sensors or check kernel modules)")
        return
    width = max(len(k) for k in captured)
    for name in sorted(captured):
        typer.echo(f"{name.ljust(width)}  {captured[name]:6.2f} °C")


_AGGREGATES = ("max", "avg")


@curve_app.command("set")
def cmd_curve_set(
    port: str = typer.Option(..., "--port", help="Fan port: 1, 2, 3, or legacy."),
    sensors: str = typer.Option(
        ..., "--sensors",
        help="Comma-separated sensor names (see `np50ctl sensors`).",
    ),
    points: str = typer.Option(
        ..., "--points",
        help='Comma-separated temp:pwm pairs, e.g. "30:20,50:40,70:80,85:100".',
    ),
    aggregate: str = typer.Option(
        "max", "--aggregate",
        help=f"How to combine sensors: one of {','.join(_AGGREGATES)}.",
    ),
    device: int = typer.Option(
        1, "--device", min=1,
        help="Nexus device index on the channel (ignored for --port legacy).",
    ),
    min_pwm_delta: int = typer.Option(
        2, "--hysteresis", min=1,
        help="Minimum PWM change (percentage points) before re-issuing a command.",
    ),
) -> None:
    """Install or replace a curve. Drops any manual fan setting for the same port/device."""
    port_key = port.lower()
    if port_key not in _PORT_MAP:
        raise typer.BadParameter(f"--port must be one of: {', '.join(_PORT_MAP)}")
    if aggregate not in _AGGREGATES:
        raise typer.BadParameter(f"--aggregate must be one of: {', '.join(_AGGREGATES)}")
    try:
        point_list = parse_points(points)
    except ValueError as e:
        raise typer.BadParameter(str(e))
    sensor_list = [s.strip() for s in sensors.split(",") if s.strip()]
    if not sensor_list:
        raise typer.BadParameter("--sensors must list at least one sensor name")

    def via_client(c: DaemonClient) -> None:
        result = c.call(
            "curve_set",
            port=port_key, device=device,
            sensors=sensor_list, aggregate=aggregate,
            points=[[t, p] for t, p in point_list],
            min_pwm_delta=min_pwm_delta,
        )
        if result.get("fan_dropped"):
            logger.info("Replaced manual fan setting on port=%s device=%d.",
                        port_key, device)
        logger.info("Curve installed: port=%s device=%d sensors=%s agg=%s points=%s",
                    port_key, device, sensor_list, aggregate, point_list)

    if not _via_daemon(via_client):
        logger.error("daemon is not running — curves require the daemon.")
        raise typer.Exit(code=1)


@curve_app.command("clear")
def cmd_curve_clear(
    port: str = typer.Option(..., "--port", help="Fan port: 1, 2, 3, or legacy."),
    device: int = typer.Option(1, "--device", min=1, help="Nexus device index."),
) -> None:
    """Remove the curve for one port/device. Fan stays at its last PWM."""
    port_key = port.lower()
    if port_key not in _PORT_MAP:
        raise typer.BadParameter(f"--port must be one of: {', '.join(_PORT_MAP)}")

    def via_client(c: DaemonClient) -> None:
        result = c.call("curve_clear", port=port_key, device=device)
        if result.get("removed"):
            logger.info("Curve removed: port=%s device=%d.", port_key, device)
        else:
            logger.info("No curve was configured on port=%s device=%d.",
                        port_key, device)

    if not _via_daemon(via_client):
        logger.error("daemon is not running — curves require the daemon.")
        raise typer.Exit(code=1)


@curve_app.command("preview")
def cmd_curve_preview(
    points: str = typer.Option(
        ..., "--points",
        help='Comma-separated temp:pwm pairs, e.g. "30:20,50:40,70:80,85:100".',
    ),
    temp_range: str = typer.Option(
        "20-90", "--range",
        help='Temperature range to plot, "min-max" in °C.',
    ),
    sensors: Optional[str] = typer.Option(
        None, "--sensors",
        help="Comma-separated sensor names to overlay the live operating point.",
    ),
    aggregate: str = typer.Option(
        "max", "--aggregate", help="How to combine sensors: max or avg.",
    ),
    width: int = typer.Option(60, "--width", min=20, max=200),
    height: int = typer.Option(15, "--height", min=5, max=50),
) -> None:
    """Render a curve as an ASCII chart without installing it."""
    try:
        point_list = parse_points(points)
        t_min, t_max = parse_range(temp_range)
    except ValueError as e:
        raise typer.BadParameter(str(e))
    if aggregate not in _AGGREGATES:
        raise typer.BadParameter(f"--aggregate must be one of: {', '.join(_AGGREGATES)}")

    current: Optional[tuple[float, int]] = None
    if sensors:
        sensor_list = [s.strip() for s in sensors.split(",") if s.strip()]
        if not sensor_list:
            raise typer.BadParameter("--sensors must list at least one sensor")
        # Prefer the daemon's view so the op-point matches what the worker sees.
        readings: dict[str, float] = {}
        client = try_connect(np50_daemon.default_socket_path())
        if client is not None:
            try:
                readings = client.call("sensors").get("sensors") or {}
            except DaemonError:
                pass
        if not readings:
            readings = available_sensors()
        c = Curve(
            port="1", device=1,
            sensors=sensor_list, aggregate=aggregate,
            points=point_list,
        )
        temp = c.aggregate_temp(readings)
        if temp is None:
            logger.warning(
                "Configured sensors %s not readable right now; op-point omitted.",
                sensor_list,
            )
        else:
            current = (temp, c.target_pwm(temp))

    chart = render_chart(point_list, t_min, t_max, width, height, current)
    typer.echo(chart)
    if current is not None:
        typer.echo(f"\ncurrent: {current[0]:.1f}°C → {current[1]}% PWM")


@curve_app.command("list")
def cmd_curve_list(
    json_output: bool = typer.Option(False, "--json", help="Emit as JSON."),
) -> None:
    """List configured curves and their last applied PWM."""
    captured: dict = {}

    def via_client(c: DaemonClient) -> None:
        captured.update(c.call("curve_list"))

    if not _via_daemon(via_client):
        logger.error("daemon is not running — curves require the daemon.")
        raise typer.Exit(code=1)

    curves = captured.get("curves") or []
    if json_output:
        typer.echo(json.dumps(curves, indent=2))
        return
    if not curves:
        typer.echo("(no curves configured)")
        return
    for c in curves:
        pts = ", ".join(f"{t}°C→{p}%" for t, p in c["points"])
        last = c.get("last")
        last_str = (f"last applied: {last['pwm']}% @ {last['temp']}°C"
                    if last else "last applied: (pending)")
        typer.echo(f"port={c['port']} device={c['device']}  agg={c['aggregate']}")
        typer.echo(f"  sensors: {', '.join(c['sensors'])}")
        typer.echo(f"  points : {pts}")
        typer.echo(f"  {last_str}")


@daemon_app.command("run")
def cmd_daemon_run() -> None:
    """Run the daemon in the foreground (Ctrl-C to stop)."""
    raise typer.Exit(code=np50_daemon.run())


@daemon_app.command("status")
def cmd_daemon_status() -> None:
    """Check whether the daemon is reachable."""
    path = np50_daemon.default_socket_path()
    client = try_connect(path)
    if client is None:
        typer.echo(f"daemon: not running (socket {path})")
        raise typer.Exit(code=1)
    client.close()
    typer.echo(f"daemon: running (socket {path})")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
