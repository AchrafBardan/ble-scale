import hashlib
import struct

import pytest
from Crypto.Cipher import AES

from ble_scale import protocol as p

# Layout checked against a real Tuya device; the values are made up.
MFR = bytes.fromhex("010300000c000c26a403a83b2b56733378ac12cdf6ce")
PRODUCT_KEY = b"\x01examplekey123456"


def test_classic_advert_uuid_is_decrypted():
    ad = p.parse_advert([p.SERVICE_A201], {p.SERVICE_A201: PRODUCT_KEY}, {p.MANUFACTURER_ID: MFR})
    assert ad == p.TuyaAdvert("examplekey123456", "0123456789abcdef", False)


def test_non_tuya_advert():
    assert p.parse_advert(["0000180f-0000-1000-8000-00805f9b34fb"], {}, {76: b"x"}) is None


def test_crc16_check_value():
    assert p.crc16(b"123456789") == 0x4B37  # CRC-16/MODBUS


@pytest.mark.parametrize("n", [0, 127, 128, 300, 20000])
def test_varint(n):
    assert p.unpack_varint(p.pack_varint(n), 0)[0] == n


WEIGHT = bytes([103, 2, 4]) + struct.pack(">i", 70500)
BATTERY = bytes([109, 1, 1, 1])


@pytest.mark.parametrize(
    "code,prefix,timestamp",
    [
        (p.RECEIVE_DP, b"", None),
        (p.RECEIVE_TIME_DP, b"\x01" + struct.pack(">I", 1700000000), 1700000000),
        (p.RECEIVE_TIME_DP, b"\x00" + b"1700000000500", 1700000000.5),
        (p.RECEIVE_SIGN_DP, b"\x00\x07\x00", None),
        (p.RECEIVE_SIGN_TIME_DP, b"\x00\x07\x00\x01" + struct.pack(">I", 1700000000), 1700000000),
    ],
)
def test_reports(code, prefix, timestamp):
    assert p.parse_report(code, prefix + WEIGHT + BATTERY) == p.Report(
        timestamp, {103: 70500, 109: True}
    )


def test_v4_report():
    data = bytes(7) + bytes([103, 2, 0, 4]) + struct.pack(">i", 70500)
    assert p.parse_report(p.RECEIVE_DP_V4, data).dps == {103: 70500}


@pytest.mark.parametrize("bad", [WEIGHT[:-1], WEIGHT + b"\x01", bytes([1, 9, 1, 0])])
def test_malformed_datapoints_raise(bad):
    with pytest.raises(p.ProtocolError):
        p.parse_report(p.RECEIVE_DP, bad)


def make(key="abcdef0123456789"):
    s = p.Session("0123456789abcdef", key, "bf0123456789abcdefgh")
    s.on_device_info(bytes([1, 0, 3, 3, 0, 1]) + b"RANDOM" + bytes(34))
    return s


def test_encode_feed_roundtrip_fragments():
    a, b = make(), make()
    seq, packets = a.encode(p.RECEIVE_DP, WEIGHT * 9, response_to=5)
    assert len(packets) > 1 and max(map(len, packets)) <= 20
    results = [b.feed(x) for x in packets]
    assert results[:-1] == [None] * (len(packets) - 1)
    assert results[-1] == p.Message(seq, 5, p.RECEIVE_DP, WEIGHT * 9)


def test_lost_packet_then_recovers():
    a, b = make(), make()
    packets = a.encode(p.RECEIVE_DP, WEIGHT * 9)[1]
    b.feed(packets[0])
    with pytest.raises(p.ProtocolError):
        b.feed(packets[2])
    assert [b.feed(x) for x in packets][-1].data == WEIGHT * 9


def test_wrong_key_raises():
    packets = make("zzzzzz").encode(p.RECEIVE_DP, WEIGHT)[1]
    other = make()
    with pytest.raises(p.ProtocolError):
        [other.feed(x) for x in packets]


def test_fd50_advert_uuid():
    # Layout checked against a real scale; the values here are made up.
    seed = bytes.fromhex("4d0000088001020304050607")
    key = hashlib.md5(seed).digest()
    mfr = bytes.fromhex("00000100") + AES.new(key, AES.MODE_CBC, key).encrypt(b"0123456789abcdef")
    ad = p.parse_advert([p.SERVICE_FD50], {p.SERVICE_FD50: seed}, {p.MANUFACTURER_ID: mfr})
    assert ad == p.TuyaAdvert(None, "0123456789abcdef", None)


@pytest.mark.parametrize("raw_time,expected", [("6553f100", 1700000000), ("00000002", None)])
def test_v4_timed_report(raw_time, expected):
    # Layout captured from a real scale, with made-up values. A tiny time
    # means its clock was not set yet.
    data = bytes.fromhex("000a0b0c0d000001" + raw_time + "0102000400001b8a07020004000001f40a04000100")
    assert p.parse_report(p.RECEIVE_TIME_DP_V4, data) == p.Report(
        expected, {1: 7050, 7: 500, 10: 0}, 0x0A0B0C0D
    )
