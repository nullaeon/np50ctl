"""
Raw libusb transport for the NP50.

cdc_acm fragments multi-packet writes and hangs the firmware, so we go
straight to the BULK endpoints.
"""

from __future__ import annotations

import errno
import logging
from typing import Optional

import usb.core
import usb.util

logger = logging.getLogger(__name__)


NP50_VENDOR_ID: int = 0x3402
NP50_PRODUCT_ID: int = 0x0901

CDC_DATA_INTERFACE_CLASS: int = 0x0A

DEFAULT_READ_TIMEOUT_MS: int = 1000
DEFAULT_WRITE_TIMEOUT_MS: int = 1000


class NP50Error(Exception):
    pass


class NP50NotFoundError(NP50Error):
    pass


class NP50PermissionError(NP50Error):
    pass


class NP50TransferError(NP50Error):
    pass


class NP50USB:
    """Single-device wrapper. Use as a context manager."""

    def __init__(
        self,
        vendor_id: int = NP50_VENDOR_ID,
        product_id: int = NP50_PRODUCT_ID,
        read_timeout_ms: int = DEFAULT_READ_TIMEOUT_MS,
        write_timeout_ms: int = DEFAULT_WRITE_TIMEOUT_MS,
    ) -> None:
        self.vendor_id = vendor_id
        self.product_id = product_id
        self.read_timeout_ms = read_timeout_ms
        self.write_timeout_ms = write_timeout_ms

        self._dev: Optional[usb.core.Device] = None
        self._interface_number: Optional[int] = None
        self._ep_in: Optional[usb.core.Endpoint] = None
        self._ep_out: Optional[usb.core.Endpoint] = None
        self._detached_interfaces: list[int] = []

    def open(self) -> "NP50USB":
        self._dev = usb.core.find(idVendor=self.vendor_id, idProduct=self.product_id)
        if self._dev is None:
            raise NP50NotFoundError(
                f"No NP50 device found (VID=0x{self.vendor_id:04x}, "
                f"PID=0x{self.product_id:04x}). Is it plugged in?"
            )

        # The kernel already configured the device. Calling set_configuration
        # here returns EBUSY because cdc_acm still owns an interface.
        cfg = self._dev.get_active_configuration()

        # cdc_acm holds both interfaces (control 0x02, data 0x0A); detach both.
        for intf in cfg:
            intf_num = intf.bInterfaceNumber
            try:
                if self._dev.is_kernel_driver_active(intf_num):
                    logger.info("Detaching kernel driver from interface %d.", intf_num)
                    self._dev.detach_kernel_driver(intf_num)
                    self._detached_interfaces.append(intf_num)
            except NotImplementedError:
                pass
            except usb.core.USBError as e:
                self._raise_for_usb_error(e, f"detach_kernel_driver({intf_num})")

        intf = self._select_data_interface(cfg)
        self._interface_number = intf.bInterfaceNumber

        try:
            usb.util.claim_interface(self._dev, self._interface_number)
        except usb.core.USBError as e:
            self._raise_for_usb_error(e, "claim_interface")

        self._ep_out, self._ep_in = self._resolve_bulk_endpoints(intf)
        return self

    def close(self) -> None:
        if self._dev is None:
            return

        try:
            if self._interface_number is not None:
                usb.util.release_interface(self._dev, self._interface_number)
        except usb.core.USBError as e:
            logger.warning("release_interface failed: %s", e)

        for intf_num in self._detached_interfaces:
            try:
                self._dev.attach_kernel_driver(intf_num)
            except (usb.core.USBError, NotImplementedError):
                pass

        usb.util.dispose_resources(self._dev)
        self._dev = None
        self._ep_in = None
        self._ep_out = None
        self._interface_number = None
        self._detached_interfaces = []

    def __enter__(self) -> "NP50USB":
        return self.open()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def write(self, payload: bytes, timeout_ms: Optional[int] = None) -> int:
        # One BULK transfer, no chunking. Chunking locks the MCU.
        if self._ep_out is None:
            raise NP50Error("Device not open.")
        timeout = self.write_timeout_ms if timeout_ms is None else timeout_ms
        try:
            n = self._ep_out.write(payload, timeout=timeout)
        except usb.core.USBError as e:
            self._raise_for_usb_error(e, "bulk write")
        logger.debug("BULK OUT wrote %d bytes: %s", n, payload.hex())
        return n

    def read(self, length: int, timeout_ms: Optional[int] = None) -> bytes:
        if self._ep_in is None:
            raise NP50Error("Device not open.")
        timeout = self.read_timeout_ms if timeout_ms is None else timeout_ms
        try:
            data = self._ep_in.read(length, timeout=timeout)
        except usb.core.USBError as e:
            self._raise_for_usb_error(e, "bulk read")
        raw = bytes(data)
        logger.debug("BULK IN got %d bytes: %s", len(raw), raw.hex())
        return raw

    @staticmethod
    def _select_data_interface(cfg: usb.core.Configuration) -> usb.core.Interface:
        for intf in cfg:
            if intf.bInterfaceClass == CDC_DATA_INTERFACE_CLASS:
                return intf
        # Fallback: any interface with both BULK IN and BULK OUT.
        for intf in cfg:
            has_in = any(
                usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN
                and usb.util.endpoint_type(ep.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK
                for ep in intf
            )
            has_out = any(
                usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_OUT
                and usb.util.endpoint_type(ep.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK
                for ep in intf
            )
            if has_in and has_out:
                return intf
        raise NP50Error("Could not find a usable BULK interface on the NP50.")

    @staticmethod
    def _resolve_bulk_endpoints(
        intf: usb.core.Interface,
    ) -> tuple[usb.core.Endpoint, usb.core.Endpoint]:
        ep_out = None
        ep_in = None
        for ep in intf:
            if usb.util.endpoint_type(ep.bmAttributes) != usb.util.ENDPOINT_TYPE_BULK:
                continue
            direction = usb.util.endpoint_direction(ep.bEndpointAddress)
            if direction == usb.util.ENDPOINT_OUT and ep_out is None:
                ep_out = ep
            elif direction == usb.util.ENDPOINT_IN and ep_in is None:
                ep_in = ep
        if ep_out is None or ep_in is None:
            raise NP50Error("Interface is missing a BULK IN or BULK OUT endpoint.")
        return ep_out, ep_in

    @staticmethod
    def _raise_for_usb_error(err: usb.core.USBError, context: str) -> None:
        if err.errno in (errno.EACCES, errno.EPERM):
            raise NP50PermissionError(
                f"Permission denied while attempting {context}. "
                "Install 99-np50.rules into /etc/udev/rules.d/, run "
                "`sudo udevadm control --reload-rules && sudo udevadm trigger`, "
                "then unplug and replug the NP50."
            ) from err
        raise NP50TransferError(f"{context} failed: {err}") from err
