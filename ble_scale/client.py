"""Bluetooth side: find the scale, connect, pair and stream its reports."""
from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator, Dict, Optional

from bleak import BleakClient, BleakScanner

from . import protocol as p

log = logging.getLogger(__name__)


class ScaleError(Exception):
    """A problem worth showing to the user as-is."""


def advert_of(adv) -> Optional[p.TuyaAdvert]:
    return p.parse_advert(adv.service_uuids, adv.service_data, adv.manufacturer_data)


async def find_scale(uuid: str, address: Optional[str] = None, timeout: Optional[float] = None):
    """Wait until the scale advertises. Scales sleep until someone steps on.

    Returns None after timeout seconds; by default waits forever.
    """
    noted = set()

    def matches(device, adv) -> bool:
        if address:
            return device.address.lower() == address.lower()
        info = advert_of(adv)
        if info is None:
            return False
        if info.uuid == uuid:
            return True
        if device.address not in noted:
            noted.add(device.address)
            log.info("ignoring other Tuya device %s (uuid %s)", device.address, info.uuid)
        return False

    return await BleakScanner.find_device_by_filter(matches, timeout=timeout)


class ScaleClient:
    """One paired connection. Use as an async context manager."""

    def __init__(self, device, config: dict, client_factory=BleakClient, timeout: float = 10):
        self._config = config
        self._timeout = timeout
        # None marks the end of the stream (disconnected).
        self._reports: asyncio.Queue = asyncio.Queue()
        self._outbox: asyncio.Queue = asyncio.Queue()
        self._pending: Dict[int, asyncio.Future] = {}
        self._error: Optional[p.ProtocolError] = None
        self._writer: Optional[asyncio.Task] = None
        self._client = client_factory(device, disconnected_callback=self._on_disconnect)

    async def __aenter__(self) -> "ScaleClient":
        await self._client.connect()
        try:
            await self._handshake()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.close()

    async def close(self) -> None:
        if self._writer:
            self._writer.cancel()
        await self._client.disconnect()

    async def reports(self) -> AsyncIterator[p.Report]:
        """Yield datapoint reports until the scale disconnects."""
        while True:
            report = await self._reports.get()
            if report is None:
                return
            yield report

    async def _handshake(self) -> None:
        services = self._client.services
        for channel in (p.CHANNEL_CLASSIC, p.CHANNEL_FD50):
            if all(services.get_characteristic(c) for c in channel):
                break
        else:
            raise ScaleError(
                "this device does not speak the Tuya BLE protocol; "
                "try `ble-scale dump ADDRESS` to see what it sends"
            )
        notify, self._write_char = channel
        c = self._config
        self._session = p.Session(
            c["uuid"], c["local_key"], c["device_id"], fd50=channel is p.CHANNEL_FD50
        )
        self._writer = asyncio.ensure_future(self._write_loop())
        await self._client.start_notify(notify, self._on_notify)

        # The session key is installed in _handle(), before any later packet.
        await self._request(*self._session.device_info_request(), what="device info")
        paired = await self._request(*self._session.pair_request(), what="pairing")
        if paired[:1] not in (b"\x00", b"\x02"):  # 2 = already paired
            raise ScaleError(
                f"scale refused pairing (code {paired.hex()}); re-run `ble-scale setup`, "
                "the local_key changes whenever the scale is re-added in the app"
            )
        # Asks the scale to push its current datapoints.
        await self._request(*self._session.encode(p.DEVICE_STATUS, b""), what="status")

    async def _request(self, seq, packets, what: str) -> bytes:
        future = asyncio.get_running_loop().create_future()
        self._pending[seq] = future
        self._outbox.put_nowait(packets)
        try:
            return await asyncio.wait_for(future, self._timeout)
        except asyncio.TimeoutError:
            detail = f" ({self._error})" if self._error else ""
            raise ScaleError(
                f"no answer to {what} request{detail}; check local_key/uuid and "
                "that the phone app is closed"
            ) from None
        finally:
            self._pending.pop(seq, None)

    async def _write_loop(self) -> None:
        # Single writer, so fragments of two messages never interleave.
        while True:
            packets = await self._outbox.get()
            try:
                for packet in packets:
                    await self._client.write_gatt_char(self._write_char, packet, response=False)
            except Exception as err:  # link died; the disconnect callback ends the stream
                log.debug("write failed: %s", err)

    def _on_notify(self, _char, packet: bytearray) -> None:
        log.debug("rx %s", packet.hex())
        try:
            msg = self._session.feed(bytes(packet))
            if msg:
                self._handle(msg)
        except p.ProtocolError as err:
            self._error = err
            log.warning("%s", err)

    def _handle(self, msg: p.Message) -> None:
        log.debug("message #%d code %#06x data %s", msg.seq, msg.code, msg.data.hex())
        if msg.code == p.DEVICE_INFO:
            self._session.on_device_info(msg.data)
        future = self._pending.get(msg.response_to)
        if future and not future.done():
            future.set_result(msg.data)
        # Parse before acknowledging: a report we could not read is not acked.
        report = p.parse_report(msg.code, msg.data)
        reply = p.reply_for(msg)
        if reply is not None:
            self._outbox.put_nowait(self._session.encode(msg.code, reply, msg.seq)[1])
        if report:
            self._reports.put_nowait(report)

    def _on_disconnect(self, _client) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ScaleError("scale disconnected during handshake"))
        self._reports.put_nowait(None)
