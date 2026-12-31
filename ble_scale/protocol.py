"""Tuya BLE wire protocol: framing, encryption and datapoint parsing (no I/O).

Protocol details follow the MIT-licensed projects PlusPlus-ua/ha_tuya_ble and
ShonP40/Tuya-BLE.
"""
from __future__ import annotations

import hashlib
import secrets
import struct
import time
from dataclasses import dataclass
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from Crypto.Cipher import AES

SERVICE_A201 = "0000a201-0000-1000-8000-00805f9b34fb"
SERVICE_FD50 = "0000fd50-0000-1000-8000-00805f9b34fb"
SERVICE_1910 = "00001910-0000-1000-8000-00805f9b34fb"
TUYA_SERVICES = (SERVICE_A201, SERVICE_FD50, SERVICE_1910)
MANUFACTURER_ID = 0x07D0

# (notify, write) characteristic pairs: classic firmware, then newer TuyaOS.
CHANNEL_CLASSIC = (
    "00002b10-0000-1000-8000-00805f9b34fb",
    "00002b11-0000-1000-8000-00805f9b34fb",
)
CHANNEL_FD50 = (
    "00000002-0000-1001-8001-00805f9b07d0",
    "00000001-0000-1001-8001-00805f9b07d0",
)

DEVICE_INFO = 0x0000
PAIR = 0x0001
DEVICE_STATUS = 0x0003
RECEIVE_DP = 0x8001
RECEIVE_TIME_DP = 0x8003
RECEIVE_SIGN_DP = 0x8004
RECEIVE_SIGN_TIME_DP = 0x8005
RECEIVE_DP_V4 = 0x8006
RECEIVE_TIME_DP_V4 = 0x8007
TIME1_REQ = 0x8011
TIME2_REQ = 0x8012

FLAG_LOGIN = 4
FLAG_SESSION = 5

DT_RAW, DT_BOOL, DT_VALUE, DT_STRING, DT_ENUM, DT_BITMAP = range(6)


class ProtocolError(Exception):
    """The device sent something we cannot decode."""


class Message(NamedTuple):
    seq: int
    response_to: int
    code: int
    data: bytes


class Report(NamedTuple):
    """Datapoints from one message; timestamp is None unless the scale sent one."""

    timestamp: Optional[float]
    dps: Dict[int, Any]
    # The scale's own number for this report (v4 only). A resent one keeps it.
    serial: Optional[int] = None


# --- advertisements ---------------------------------------------------------


@dataclass
class TuyaAdvert:
    product: Optional[str]
    uuid: Optional[str]
    bound: Optional[bool]


def parse_advert(service_uuids, service_data, manufacturer_data) -> Optional[TuyaAdvert]:
    """Return Tuya details for an advertisement, or None if it isn't Tuya."""
    mfr = manufacturer_data.get(MANUFACTURER_ID)
    seen = set(service_uuids) | set(service_data)
    if mfr is None and not seen.intersection(TUYA_SERVICES):
        return None

    mfr = bytes(mfr or b"")
    classic = bytes(service_data.get(SERVICE_A201) or b"")
    newer = bytes(service_data.get(SERVICE_FD50) or b"")
    if newer:
        # TuyaOS: the whole service data is the seed, the uuid follows 4 bytes.
        return TuyaAdvert(None, _decrypt_uuid(newer, mfr[4:]), None)
    # First byte: 0 = product id, 1 = product key. Both work as cipher seed.
    product = classic[1:] if classic[:1] in (b"\0", b"\1") else b""
    bound = bool(mfr[0] & 0x80) if len(mfr) > 6 else None
    return TuyaAdvert(_printable(product), _decrypt_uuid(product, mfr[6:]), bound)


def _decrypt_uuid(seed: bytes, encrypted: bytes) -> Optional[str]:
    if not seed or not encrypted or len(encrypted) % 16:
        return None
    key = hashlib.md5(seed).digest()
    return _printable(AES.new(key, AES.MODE_CBC, key).decrypt(encrypted))


def _printable(raw: Optional[bytes]) -> Optional[str]:
    try:
        text = (raw or b"").rstrip(b"\0").decode("ascii")
    except UnicodeDecodeError:
        return None
    return text if text and text.isprintable() else None


# --- primitives -------------------------------------------------------------


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def pack_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def unpack_varint(data: bytes, pos: int) -> Tuple[int, int]:
    value = 0
    for shift in range(0, 28, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
    raise ProtocolError("bad varint in packet header")


# --- datapoints -------------------------------------------------------------


def parse_dps(data: bytes, pos: int, len_size: int = 1) -> Dict[int, Any]:
    """Parse {id:1, type:1, len:len_size, value:len}* and consume all of data."""
    dps: Dict[int, Any] = {}
    while pos < len(data):
        start = pos + 2 + len_size
        if start > len(data):
            raise ProtocolError(f"truncated datapoint header: {data.hex()}")
        dp_id, dp_type = data[pos], data[pos + 1]
        end = start + int.from_bytes(data[pos + 2 : start], "big")
        if end > len(data):
            raise ProtocolError(f"truncated datapoint {dp_id}: {data.hex()}")
        raw = bytes(data[start:end])
        if dp_type in (DT_RAW, DT_BITMAP):
            value: Any = raw.hex()
        elif dp_type == DT_BOOL:
            value = any(raw)
        elif dp_type in (DT_VALUE, DT_ENUM):
            value = int.from_bytes(raw, "big", signed=dp_type == DT_VALUE)
        elif dp_type == DT_STRING:
            value = raw.decode("utf-8", "replace")
        else:
            raise ProtocolError(f"unknown datapoint type {dp_type}: {data.hex()}")
        dps[dp_id] = value
        pos = end
    return dps


def _real_time(seconds: float) -> Optional[float]:
    """None if the scale's clock was not set yet (it then counts from zero)."""
    return seconds if seconds > 1_500_000_000 else None


def _parse_timestamp(data: bytes, pos: int) -> Tuple[Optional[float], int]:
    kind = data[pos] if pos < len(data) else None
    pos += 1
    try:
        if kind == 0:
            return _real_time(int(data[pos : pos + 13].decode()) / 1000), pos + 13
        if kind == 1:
            return _real_time(float(struct.unpack_from(">I", data, pos)[0])), pos + 4
    except (ValueError, struct.error):
        pass
    raise ProtocolError(f"bad timestamp in report: {data.hex()}")


def _serial(data: bytes) -> int:
    return int.from_bytes(data[1:5], "big")


def parse_report(code: int, data: bytes) -> Optional[Report]:
    """Decode a datapoint report, or return None if code is not one."""
    if code == RECEIVE_DP:
        return Report(None, parse_dps(data, 0))
    if code == RECEIVE_TIME_DP:
        timestamp, pos = _parse_timestamp(data, 0)
        return Report(timestamp, parse_dps(data, pos))
    if code == RECEIVE_SIGN_DP:
        return Report(None, parse_dps(data, 3))
    if code == RECEIVE_SIGN_TIME_DP:
        timestamp, pos = _parse_timestamp(data, 3)
        return Report(timestamp, parse_dps(data, pos))
    if code == RECEIVE_DP_V4:
        # 7-byte header (sequence and flags), then datapoints with 2-byte lengths
        return Report(None, parse_dps(data, 7, len_size=2), _serial(data))
    if code == RECEIVE_TIME_DP_V4:
        timestamp, pos = _parse_timestamp(data, 7)
        return Report(timestamp, parse_dps(data, pos, len_size=2), _serial(data))
    return None


def reply_for(msg: Message) -> Optional[bytes]:
    """Payload the device expects back for a message, or None for no reply."""
    if msg.code in (RECEIVE_DP, RECEIVE_TIME_DP):
        return b""
    if msg.code in (RECEIVE_DP_V4, RECEIVE_TIME_DP_V4):
        return msg.data[:7] + b"\0"  # echo the header, then status 0 = ok
    if msg.code in (RECEIVE_SIGN_DP, RECEIVE_SIGN_TIME_DP):
        return msg.data[:3] + b"\0"
    if msg.code in (TIME1_REQ, TIME2_REQ):
        now = time.time()
        local = time.localtime(now)
        tz = struct.pack(">h", local.tm_gmtoff // 36)  # hundredths of an hour
        if msg.code == TIME1_REQ:
            return str(int(now * 1000)).encode() + tz
        return bytes((local.tm_year % 100, *local[1:7])) + tz
    return None


# --- session ----------------------------------------------------------------


class Session:
    """Keys, sequence numbers and packet reassembly for one connection."""

    def __init__(self, uuid: str, local_key: str, device_id: str, fd50: bool = False):
        self._key6 = local_key[:6].encode()
        self._pair_payload = (uuid.encode() + self._key6 + device_id.encode()).ljust(44, b"\0")
        self._login_key = hashlib.md5(self._key6).digest()
        self._session_key: Optional[bytes] = None
        self._fd50 = fd50
        self._version = 2
        self._seq = 0
        self._buffer = bytearray()
        self._expected_packet = 0
        self._expected_length = 0

    def device_info_request(self) -> Tuple[int, List[bytes]]:
        # FD50 firmware wants its payload in a single large write.
        if self._fd50:
            return self.encode(DEVICE_INFO, b"\x00\xf3", mtu=244)
        return self.encode(DEVICE_INFO, b"")

    def pair_request(self) -> Tuple[int, List[bytes]]:
        return self.encode(PAIR, self._pair_payload)

    def on_device_info(self, data: bytes) -> None:
        if len(data) < 12:
            raise ProtocolError(f"short device info: {data.hex()}")
        self._version = data[2]
        self._session_key = hashlib.md5(self._key6 + data[6:12]).digest()

    def encode(
        self, code: int, data: bytes, response_to: int = 0, mtu: int = 20
    ) -> Tuple[int, List[bytes]]:
        """Encrypt and fragment a message; returns (sequence number, packets)."""
        if code == DEVICE_INFO:
            flag, key = FLAG_LOGIN, self._login_key
        elif self._session_key:
            flag, key = FLAG_SESSION, self._session_key
        else:
            raise ProtocolError("no session key yet")
        self._seq += 1
        raw = struct.pack(">IIHH", self._seq, response_to, code, len(data)) + data
        raw += struct.pack(">H", crc16(raw))
        raw += b"\0" * (-len(raw) % 16)
        iv = secrets.token_bytes(16)
        body = bytes([flag]) + iv + AES.new(key, AES.MODE_CBC, iv).encrypt(raw)

        packets: List[bytes] = []
        pos = 0
        while pos < len(body):
            head = pack_varint(len(packets))
            if not packets:
                head += pack_varint(len(body)) + bytes([(self._version << 4) & 0xFF])
            chunk = body[pos : pos + mtu - len(head)]
            packets.append(head + chunk)
            pos += len(chunk)
        return self._seq, packets

    def feed(self, packet: bytes) -> Optional[Message]:
        """Add one notification; returns a message once it is complete."""
        number, pos = unpack_varint(packet, 0)
        if number == 0:
            self._buffer.clear()
            self._expected_length, pos = unpack_varint(packet, pos)
            pos += 1  # protocol version
        elif number != self._expected_packet:
            expected, self._expected_packet = self._expected_packet, 0
            self._buffer.clear()
            raise ProtocolError(f"lost packet: got {number}, expected {expected}")
        self._buffer += packet[pos:]
        self._expected_packet = number + 1
        if len(self._buffer) < self._expected_length:
            return None
        body = bytes(self._buffer)
        self._buffer.clear()
        self._expected_packet = 0
        if len(body) != self._expected_length:
            raise ProtocolError("message longer than announced")
        return self._decrypt(body)

    def _decrypt(self, body: bytes) -> Message:
        flag = body[0] if body else None
        if flag in (14, 15):
            raise ProtocolError(
                "this scale uses Tuya's newer 'sec_key' encryption, which is not supported"
            )
        key = {FLAG_LOGIN: self._login_key, FLAG_SESSION: self._session_key}.get(flag)
        if key is None:
            raise ProtocolError(f"no key for security flag {flag}")
        if len(body) < 33 or (len(body) - 17) % 16:
            raise ProtocolError("bad encrypted length")
        raw = AES.new(key, AES.MODE_CBC, body[1:17]).decrypt(body[17:])
        seq, response_to, code, length = struct.unpack_from(">IIHH", raw)
        end = 12 + length
        if end + 2 > len(raw) or crc16(raw[:end]) != struct.unpack_from(">H", raw, end)[0]:
            raise ProtocolError("checksum mismatch (wrong local_key?)")
        return Message(seq, response_to, code, raw[12:end])
