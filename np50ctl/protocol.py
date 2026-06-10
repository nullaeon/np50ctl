"""
NP50 wire-protocol builders and parsers.

Layouts from https://hackmd.io/3X_ojT77Sr-sLt5Fo2CYMQ. Three frame families,
distinguished by the first two bytes. No checksum.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Sequence


HDR_CONTROL = bytes((0xFF, 0xCC))
HDR_FIRMWARE = bytes((0xFF, 0xDD))
HDR_LED_STREAM = bytes((0xFF, 0xEE))


class CoolingMode(IntEnum):
    SOFTWARE = 0x01
    MOTHERBOARD = 0x02
    STATIC = 0x03


class FanPort(IntEnum):
    LEGACY_4PIN = 0x00
    NEXUS_1 = 0x01
    NEXUS_2 = 0x02
    NEXUS_3 = 0x03


class LedChannel(IntEnum):
    LOGO_AND_PORT_1 = 0x01
    PORT_2 = 0x02
    PORT_3 = 0x03


class Warning(IntEnum):
    NONE = 0x00
    OVER_18_PER_CHANNEL = 0x01
    OVER_54_TOTAL = 0x02
    OVER_249_LEDS = 0x03
    OVERLOAD_CH1 = 0x04
    OVERLOAD_CH2 = 0x05
    OVERLOAD_CH3 = 0x06


LEN_GET_INFO = 4
LEN_SET_COOLING_MODE = 12
LEN_FAN_PWM = 12
LEN_GET_INFO_RESPONSE = 14


@dataclass(frozen=True)
class Telemetry:
    fan_rpm: int
    temperature_raw: int
    temperature_voltage: float
    noise_raw: int
    mode: CoolingMode
    warning: Warning

    def as_dict(self) -> dict:
        return {
            "fan_rpm": self.fan_rpm,
            "temperature_raw": self.temperature_raw,
            "temperature_voltage": round(self.temperature_voltage, 4),
            "noise_raw": self.noise_raw,
            "mode": self.mode.name,
            "warning": self.warning.name,
        }


class NP50Protocol:
    """Frame builders and parsers. No I/O."""

    @staticmethod
    def build_get_info_payload() -> bytes:
        # Function 1: doubles as status read and 5s keep-alive.
        return HDR_CONTROL + bytes((0x01, 0x00))

    @staticmethod
    def parse_get_info_response(raw: bytes) -> Telemetry:
        if len(raw) < LEN_GET_INFO_RESPONSE:
            raise ValueError(
                f"Get-info response too short: {len(raw)} bytes "
                f"(expected at least {LEN_GET_INFO_RESPONSE})"
            )
        if raw[0] != 0xFF or raw[1] != 0xCC:
            raise ValueError(f"Bad response header: {raw[:2].hex()} (expected ffcc)")

        noise_h, noise_l = raw[3], raw[4]
        temp_h, temp_l = raw[7], raw[8]
        rpm_h, rpm_l = raw[9], raw[10]
        mode_byte = raw[12]
        warn_byte = raw[13]

        # Decimal-packed, not the usual H*256+L. Easy to miss.
        temperature_raw = temp_h * 100 + temp_l
        voltage = 3.3 * (temperature_raw / 4096.0)

        rpm_packed = rpm_h * 100 + rpm_l
        rpm = int(150000 / rpm_packed) if rpm_packed > 0 else 0

        return Telemetry(
            fan_rpm=rpm,
            temperature_raw=temperature_raw,
            temperature_voltage=voltage,
            noise_raw=noise_h * 100 + noise_l,
            mode=CoolingMode(mode_byte) if mode_byte in CoolingMode._value2member_map_
            else CoolingMode.SOFTWARE,
            warning=Warning(warn_byte) if warn_byte in Warning._value2member_map_
            else Warning.NONE,
        )

    @staticmethod
    def build_set_cooling_mode_payload(mode: CoolingMode) -> bytes:
        # Function 3. Required before fan PWM commands take effect.
        frame = bytearray(LEN_SET_COOLING_MODE)
        frame[0:4] = HDR_CONTROL + bytes((0x02, 0x00))
        frame[4] = int(mode)
        return bytes(frame)

    @classmethod
    def build_fan_pwm_payload(
        cls,
        port: FanPort,
        speed_percent: int,
        nexus_device_index: int = 1,
    ) -> bytes:
        """Set `port` to `speed_percent` (0..100). Function 4 for legacy, 5 for Nexus."""
        if not 0 <= speed_percent <= 100:
            raise ValueError(f"speed_percent must be 0..100, got {speed_percent}")

        frame = bytearray(LEN_FAN_PWM)
        frame[0:3] = HDR_CONTROL + bytes((0x02,))

        if port == FanPort.LEGACY_4PIN:
            frame[3] = 0x00
            frame[4] = 0x00
            frame[5] = speed_percent
            frame[6] = 0x00
        else:
            if nexus_device_index < 1:
                raise ValueError("nexus_device_index must be >= 1")
            frame[3] = int(port)
            frame[4] = nexus_device_index & 0xFF
            frame[5] = 0x00
            frame[6] = speed_percent
            frame[7] = 0x00

        return bytes(frame)

    @staticmethod
    def build_led_stream_payload(
        channel: LedChannel,
        leds: Sequence[tuple[int, int, int]],
    ) -> bytes:
        # Function 11. Wire format is GRB per LED with a big-endian 16-bit count.
        n = len(leds)
        if n == 0:
            raise ValueError("Need at least one LED")
        if n > 0xFFFF:
            raise ValueError(f"Too many LEDs: {n}")

        for i, (r, g, b) in enumerate(leds):
            for name, v in (("R", r), ("G", g), ("B", b)):
                if not 0 <= v <= 255:
                    raise ValueError(f"LED {i} {name}={v} out of range 0..255")

        header = HDR_LED_STREAM + bytes((
            0x01,
            int(channel),
            (n >> 8) & 0xFF,
            n & 0xFF,
            0x00,
        ))

        body = bytearray(3 * n)
        for i, (r, g, b) in enumerate(leds):
            body[3 * i + 0] = g
            body[3 * i + 1] = r
            body[3 * i + 2] = b

        return bytes(header) + bytes(body)

    @classmethod
    def build_solid_color_payload(
        cls,
        channel: LedChannel,
        led_count: int,
        red: int,
        green: int,
        blue: int,
    ) -> bytes:
        return cls.build_led_stream_payload(channel, [(red, green, blue)] * led_count)

    @staticmethod
    def parse_hex_color(hex_color: str) -> tuple[int, int, int]:
        h = hex_color.lstrip("#")
        if len(h) != 6:
            raise ValueError(f"Invalid hex colour: {hex_color!r}")
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
