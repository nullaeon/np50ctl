# np50ctl

User-space Linux control for the HYTE NP50 Nexus Portal — manual fan PWM,
RGB, temperature-driven fan curves, live monitoring.

```
np50ctl status
np50ctl fan set --port 1 --speed 50
np50ctl curve set --port 2 --sensors k10temp.Tctl,amdgpu.edge \
    --points 30:20,50:40,70:85,85:100
np50ctl monitor
```

## What it does

- Talks to the NP50 over raw libusb (the cdc_acm kernel driver hangs the
  firmware, so we bypass it).
- Runs as a small user-level systemd daemon that holds the device open,
  keeps it in software-control mode, and accepts CLI commands over a
  Unix socket.
- Settings persist across reboots — fan speeds, RGB colours, and
  temperature curves are replayed when the daemon starts.
- Auto-reconnects if you replug the device.
- Fan curves read live temperatures via `psutil` (CPU, GPU, NVMe, etc.)
  and interpolate target PWMs with optional hysteresis.

## Requirements

- Linux. Tested on Ubuntu 24.04 with kernel 6.x.
- Python 3.10+.
- A HYTE NP50 Nexus Portal (USB VID/PID `3402:0901`).
- `libusb-1.0` available on the system.

## Install

### 1. System packages

```bash
sudo apt install python3-venv libusb-1.0-0
```

### 2. The CLI

Pick one of two install methods.

**Option A: pipx (recommended for daily use).** Isolated environment,
binary on PATH, easy to upgrade or uninstall.

```bash
sudo apt install pipx
cd ~/np50ctl
pipx install .
pipx ensurepath        # adds ~/.local/bin to PATH if it isn't already
```

**Option B: editable venv (recommended if you'll modify the code).**

```bash
cd ~/np50ctl
python3 -m venv .venv
.venv/bin/pip install -e .
ln -s "$PWD/.venv/bin/np50ctl" ~/.local/bin/np50ctl
```

Either way, `which np50ctl` should now print `~/.local/bin/np50ctl`.

### 3. udev rule

So that your user can open the NP50 without root:

```bash
cd ~/np50ctl
sudo cp 99-np50.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
```

Then unplug and replug the NP50 once. Confirm:

```bash
ls -l /dev/bus/usb/$(lsusb | awk '/HYTE NP50/ {print $2"/"substr($4,1,3)}')
# crw-rw---- 1 root plugdev ...
```

You need to be in the `plugdev` group — `groups` should list it. Most
distros put your user there at install time. If not:

```bash
sudo usermod -aG plugdev "$USER"   # log out + in for it to take effect
```

### 4. systemd user unit

This is what makes the daemon auto-start on login:

```bash
mkdir -p ~/.config/systemd/user
cp ~/np50ctl/np50ctl.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now np50ctl.service
systemctl --user status np50ctl    # should be active (running)
```

That's it.

## Usage

All commands route through the daemon when it's running. When it isn't,
they fall back to one-shot direct USB — settings still apply, but the
controller reverts to hardware fallback ~5 seconds after the CLI exits.

### Live state

```bash
np50ctl status                # one-shot telemetry table
np50ctl status --json
np50ctl monitor               # live dashboard; Ctrl-C to quit
np50ctl monitor --interval 0.5
np50ctl monitor --once
np50ctl sensors               # every temperature sensor visible to curves
```

### Fans

```bash
np50ctl fan set --port 1 --speed 50
np50ctl fan set --port 2 --speed 100
np50ctl fan set --port 3 --speed 75
np50ctl fan set --port legacy --speed 30
np50ctl fan set --port 1 --speed 60 --device 2   # second fan on Nexus port 1
```

Setting a fan manually drops any curve on the same port/device.

### RGB

Currently supports static fills per channel. The HackMD protocol doc only
documents static streaming — animations would be implemented client-side
in the daemon if added.

```bash
np50ctl rgb set --channel 1 --count 6 --color "#FF8800"
np50ctl rgb set --channel 2 --count 24 --color FFFFFF
```

- Channel 1 covers the logo (6 LEDs) plus Port 1 devices.
- Channel 2/3 cover the matching Nexus ports.
- `--count` is how many LEDs to fill on the channel; check your hardware.

### Temperature curves

Curves run inside the daemon. Each curve points at one fan port and a list
of sensors, aggregated as `max` or `avg`, mapped to PWM via linear
interpolation between breakpoints.

```bash
# Discover sensor names
np50ctl sensors

# Try a curve without installing it
np50ctl curve preview \
  --points 30:20,50:40,70:85,85:100 \
  --sensors k10temp.Tctl,amdgpu.edge

# Install it
np50ctl curve set --port 1 \
  --sensors k10temp.Tctl,amdgpu.edge \
  --aggregate max \
  --points 30:20,50:40,70:85,85:100 \
  --hysteresis 5

# Apply the same curve to ports 2 and 3
np50ctl curve set --port 2 --sensors k10temp.Tctl,amdgpu.edge --points 30:20,50:40,70:85,85:100
np50ctl curve set --port 3 --sensors k10temp.Tctl,amdgpu.edge --points 30:20,50:40,70:85,85:100

# Inspect
np50ctl curve list
np50ctl curve list --json

# Remove
np50ctl curve clear --port 1
```

Notes:

- `--hysteresis N` (default 2) means the daemon only re-issues a PWM if
  the target differs from the last applied value by at least N percentage
  points. Raise it (5-10) if you see fans oscillating near a breakpoint.
- A manual `fan set` on a port that has a curve removes the curve.
- A `curve set` on a port that has a manual fan setting removes the
  manual setting.

## Daemon lifecycle

```bash
systemctl --user status np50ctl
systemctl --user restart np50ctl
systemctl --user stop np50ctl
systemctl --user start np50ctl
journalctl --user -u np50ctl -f         # live logs
journalctl --user -u np50ctl -n 100     # last 100 lines

# Verify the daemon is reachable from the CLI side
np50ctl daemon status
```

The daemon can also be run in the foreground for debugging:

```bash
systemctl --user stop np50ctl
np50ctl daemon run                       # Ctrl-C to stop
```

## Files and locations

| Path | Purpose |
| --- | --- |
| `~/.local/state/np50ctl/state.json` | Persisted fan/RGB/curve settings, replayed on daemon start |
| `$XDG_RUNTIME_DIR/np50ctl.sock` | Unix-domain socket, mode `0600`, user-only |
| `/etc/udev/rules.d/99-np50.rules` | Grants `plugdev` group rw on the NP50 USB node |
| `~/.config/systemd/user/np50ctl.service` | systemd user unit |

To wipe persisted state:

```bash
systemctl --user stop np50ctl
rm ~/.local/state/np50ctl/state.json
systemctl --user start np50ctl
```

## How it works

Three layers, separated so each one is testable on its own.

**`usb_io.py`** — raw libusb transport. Detaches the cdc_acm kernel driver
from both CDC interfaces, claims the data interface, resolves the BULK
endpoints, and exposes `read()` / `write()`. Each write is a single BULK
transfer; chunking locks the MCU.

**`protocol.py`** — frame builders and parsers. Pure data, no I/O. Three
frame families distinguished by header (`FF CC` for control/cooling,
`FF DD` for firmware version, `FF EE` for LED streaming). No checksums.
Numbers in the telemetry response are decimal-packed (`H*100 + L`, not
the usual `H*256 + L`). Reference doc:
https://hackmd.io/3X_ojT77Sr-sLt5Fo2CYMQ.

**`daemon.py`** — owns the single USB session, runs three threads:

- *Request handler thread* per accepted Unix socket connection. One JSON
  line in, one JSON line out, connection closes.
- *Keep-alive thread*, every 2s: pings `Get NP50 Info` so the firmware
  stays in software mode. Also acts as the reconnect loop — if the USB
  session is gone, it tries to re-open every 2s. First failure logs a
  warning; subsequent retries are silent until it reconnects.
- *Curve worker thread*, every 3s: reads sensors via `psutil`, evaluates
  each configured curve, applies the new PWM if it crosses the hysteresis
  threshold.

A single `_usb_lock` serializes all USB I/O across threads.

**`client.py`** — small client for the CLI. One connection per call
(matches the daemon's one-shot handler design).

**`curve.py`** — sensor enumeration via `psutil.sensors_temperatures`,
the `Curve` dataclass, and `render_chart()` for the ASCII preview.

**`cli.py`** — Typer-based command surface. Every command first tries the
daemon; falls back to a one-shot direct USB session if the daemon isn't
reachable.

## Protocol gotchas

If you're extending the protocol layer, watch for these:

- **5-second software-mode timeout.** Skip a `Get NP50 Info` for >5 seconds
  and the controller falls back to hardware curves. The daemon's
  keep-alive thread runs at 2s.
- **cdc_acm fragments writes.** The Linux serial driver splits a single
  write into multiple BULK transfers, which the firmware can't handle
  cleanly. That's the entire reason we use libusb.
- **Set software mode before every state-changing command.** We re-assert
  it in `_apply_fan_pwm_locked` and `_h_rgb_set`. Keep-alive alone
  appears to be insufficient on some firmware revisions.
- **GRB, not RGB.** LED streaming reorders to `G, R, B` per LED, with a
  big-endian 16-bit LED count.
- **Decimal-packed telemetry.** Temperature and RPM in the Get Info
  response are encoded as `high*100 + low`, not `high*256 + low`.
- **No checksums.** Every frame is raw bytes straight to BULK OUT.

## Troubleshooting

**`No NP50 device found`** — confirm `lsusb` shows `3402:0901`. Try a
different USB port (some hubs misbehave).

**`Permission denied`** during `set_configuration` or `claim_interface`
— udev rule isn't applied yet, or your user isn't in `plugdev`. After
fixing, unplug and replug the device.

**`Resource busy`** on `set_configuration` — should be impossible now;
the daemon detaches the kernel driver from both CDC interfaces before
claiming. If you see it, `lsof | grep ttyACM` to find who else is
holding it.

**Daemon says `Cannot reach NP50` after every restart** — confirm the
device is plugged in and the udev rule is installed. The daemon stays
running; CLI commands return `device not connected` until it reconnects.

**Fan curve isn't reacting** — `np50ctl monitor` shows whether the daemon
is reading your sensors correctly and what PWM it last applied.
`journalctl --user -u np50ctl -f` shows every curve tick that crosses
the hysteresis threshold.

**Settings don't persist** — check `~/.local/state/np50ctl/state.json`
exists and is non-empty. The daemon needs write access to
`$XDG_STATE_HOME` (defaults to `~/.local/state`).

**CLI commands silently fail** — run with `-v` for byte-level traces:
`np50ctl -v fan set --port 1 --speed 50`. If the daemon path is used,
also tail `journalctl --user -u np50ctl -f`.

## Development

```
np50ctl/
├── pyproject.toml         project metadata + `np50ctl` entry point
├── requirements.txt       ad-hoc install list (pyproject is canonical)
├── 99-np50.rules          udev rule
├── np50ctl.service        systemd user unit
└── np50ctl/               the package
    ├── __init__.py
    ├── cli.py             Typer command surface
    ├── client.py          one-shot Unix socket client
    ├── curve.py           sensor reads + curve interpolation + chart
    ├── daemon.py          long-running daemon + state persistence
    ├── protocol.py        wire-format builders and parsers
    └── usb_io.py          raw libusb transport
```

Editable install:

```bash
.venv/bin/pip install -e .
```

After code changes, restart the daemon to pick them up:

```bash
systemctl --user restart np50ctl
```

The package has no test suite yet. Useful manual tests:

- `np50ctl status` and `np50ctl monitor` should both show the same mode
  and warning state.
- `np50ctl -v fan set ...` with the daemon stopped should print the exact
  bytes going out on the BULK OUT endpoint.
- `np50ctl curve preview --points ... --sensors ...` should report the
  same operating point as the daemon would apply.

## License

MIT.

## Credits

Protocol reverse-engineering by the HackMD authors at
https://hackmd.io/3X_ojT77Sr-sLt5Fo2CYMQ.
