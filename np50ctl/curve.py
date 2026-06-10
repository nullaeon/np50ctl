"""
Fan curves: sensor reads, interpolation, ASCII preview.

Sensor IDs are "chip.label" strings; spaces in labels are folded to '_' so
they survive a shell.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import psutil


SENSOR_SEP = "."


def _canonical(name: str) -> str:
    return name.strip().replace(" ", "_")


def available_sensors() -> dict[str, float]:
    """`{"chip.label": °C}` for every readable hwmon temperature."""
    out: dict[str, float] = {}
    try:
        groups = psutil.sensors_temperatures(fahrenheit=False)
    except (AttributeError, OSError):
        return out
    for chip, readings in groups.items():
        unlabeled = 0
        for r in readings:
            if r.label:
                label = _canonical(r.label)
            else:
                # Unlabeled sensors get a numeric tail so they stay addressable.
                label = str(unlabeled)
                unlabeled += 1
            out[f"{chip}{SENSOR_SEP}{label}"] = float(r.current)
    return out


@dataclass
class Curve:
    port: str
    device: int
    sensors: list[str]
    aggregate: str
    points: list[tuple[float, int]]
    min_pwm_delta: int = 2

    AGGREGATES = ("max", "avg")

    def __post_init__(self) -> None:
        self.sensors = [_canonical(s) for s in self.sensors]
        if not self.sensors:
            raise ValueError("Curve needs at least one sensor")
        if self.aggregate not in self.AGGREGATES:
            raise ValueError(
                f"aggregate must be one of {self.AGGREGATES}, got {self.aggregate!r}"
            )
        if not self.points:
            raise ValueError("Curve needs at least one (temp, pwm) point")
        self.points = sorted(((float(t), int(p)) for t, p in self.points),
                             key=lambda tp: tp[0])
        for t, p in self.points:
            if not 0 <= p <= 100:
                raise ValueError(f"PWM must be 0..100, got {p} (at {t}°C)")
        if self.min_pwm_delta < 1:
            raise ValueError("min_pwm_delta must be >= 1")

    def aggregate_temp(self, readings: dict[str, float]) -> Optional[float]:
        """None if none of my sensors are readable."""
        mine = [readings[s] for s in self.sensors if s in readings]
        if not mine:
            return None
        if self.aggregate == "max":
            return max(mine)
        return sum(mine) / len(mine)

    def target_pwm(self, temp_c: float) -> int:
        """Linear between adjacent points; clamped at both ends."""
        pts = self.points
        if temp_c <= pts[0][0]:
            return pts[0][1]
        if temp_c >= pts[-1][0]:
            return pts[-1][1]
        for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
            if t0 <= temp_c <= t1:
                span = t1 - t0
                if span <= 0:
                    return p1
                frac = (temp_c - t0) / span
                return int(round(p0 + frac * (p1 - p0)))
        return pts[-1][1]

    def to_dict(self) -> dict:
        return {
            "port": self.port,
            "device": self.device,
            "sensors": list(self.sensors),
            "aggregate": self.aggregate,
            "points": [[t, p] for t, p in self.points],
            "min_pwm_delta": self.min_pwm_delta,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Curve":
        return cls(
            port=str(d["port"]).lower(),
            device=int(d.get("device", 1)),
            sensors=list(d["sensors"]),
            aggregate=str(d["aggregate"]),
            points=[(float(t), int(p)) for t, p in d["points"]],
            min_pwm_delta=int(d.get("min_pwm_delta", 2)),
        )


def parse_points(spec: str) -> list[tuple[float, int]]:
    """'T:P,T:P,...' -> list of (temp_c, pwm_percent)."""
    out: list[tuple[float, int]] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" not in chunk:
            raise ValueError(f"bad point {chunk!r} (expected 'temp:pwm')")
        t_s, p_s = chunk.split(":", 1)
        try:
            out.append((float(t_s), int(p_s)))
        except ValueError as e:
            raise ValueError(f"bad point {chunk!r}: {e}") from e
    if not out:
        raise ValueError("points string is empty")
    return out


def parse_range(spec: str) -> tuple[float, float]:
    """'min-max' -> (min, max)."""
    if "-" not in spec:
        raise ValueError(f"bad range {spec!r} (expected 'min-max')")
    lo_s, hi_s = spec.split("-", 1)
    lo, hi = float(lo_s), float(hi_s)
    if hi <= lo:
        raise ValueError(f"range max must exceed min, got {spec!r}")
    return lo, hi


def render_chart(
    points: list[tuple[float, int]],
    temp_min: float = 20.0,
    temp_max: float = 90.0,
    width: int = 60,
    height: int = 15,
    current: Optional[tuple[float, int]] = None,
) -> str:
    """ASCII curve plot. `current` highlights a (temp, pwm) op-point."""
    if temp_max <= temp_min:
        raise ValueError("temp_max must exceed temp_min")
    if width < 20 or height < 5:
        raise ValueError("chart dimensions too small (need width>=20, height>=5)")

    # Reuse Curve.target_pwm for interpolation; sensors/port are unused here.
    curve = Curve(
        port="1", device=1,
        sensors=["chart"], aggregate="max",
        points=list(points),
    )

    span = temp_max - temp_min
    grid = [[" "] * width for _ in range(height)]

    def to_xy(temp: float, pwm: int) -> tuple[int, int]:
        x = int(round((temp - temp_min) / span * (width - 1)))
        y = (height - 1) - int(round(pwm / 100 * (height - 1)))
        return max(0, min(width - 1, x)), max(0, min(height - 1, y))

    for x in range(width):
        t = temp_min + (x / (width - 1)) * span
        p = curve.target_pwm(t)
        _, y = to_xy(t, p)
        if grid[y][x] == " ":
            grid[y][x] = "."

    for t, p in curve.points:
        if not (temp_min <= t <= temp_max):
            continue
        x, y = to_xy(t, p)
        grid[y][x] = "*"

    if current is not None:
        ct, cp = current
        if temp_min <= ct <= temp_max:
            x, y = to_xy(ct, cp)
            grid[y][x] = "@"

    lines: list[str] = []
    for i in range(height):
        pct = 100 - int(round(i * 100 / (height - 1)))
        label = f"{pct:>3}% |" if (i == 0 or i == height - 1 or i % 3 == 0) else "     |"
        lines.append(label + "".join(grid[i]))
    lines.append("     +" + "-" * width)

    x_labels = [" "] * (6 + width)
    mid = (temp_min + temp_max) / 2
    for tick_t in (temp_min, mid, temp_max):
        x = int(round((tick_t - temp_min) / span * (width - 1)))
        text = f"{tick_t:.0f}°C"
        start = max(6, 6 + x - len(text) // 2)
        for j, ch in enumerate(text):
            if start + j < len(x_labels):
                x_labels[start + j] = ch
    lines.append("".join(x_labels))

    legend = "  *  breakpoint    .  interpolated"
    if current is not None:
        legend += "    @  current op-point"
    lines.append(legend)
    return "\n".join(lines)
