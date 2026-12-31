"""End to end against a simulated scale speaking the encrypted protocol."""
import asyncio
import json
import struct

import pytest

from ble_scale import cli, protocol as p
from ble_scale.client import ScaleClient, ScaleError

CONFIG = {
    "uuid": "0123456789abcdef",
    "local_key": "abcdef0123456789",
    "device_id": "bf0123456789abcdefgh",
    "profile": {"height_cm": 180, "birth_date": "1990-01-01", "sex": "M"},
}
INFO = bytes([1, 0, 3, 3, 0, 1]) + b"RANDOM" + bytes(34)


def value(dp, n):
    return bytes([dp, 2, 4]) + struct.pack(">i", n)


class FakeScale:
    """Stands in for BleakClient; decrypts requests and answers like a scale."""

    key = CONFIG["local_key"]
    channel = p.CHANNEL_CLASSIC
    pair_result = b"\x00"

    def __init__(self, _device, disconnected_callback):
        self.on_disconnect = disconnected_callback
        self.services = self
        self.session = p.Session(CONFIG["uuid"], self.key, CONFIG["device_id"])
        self.received = []

    def get_characteristic(self, uuid):
        return uuid if uuid in self.channel else None

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def start_notify(self, _char, callback):
        self.notify = callback

    def send(self, code, data, response_to=0):
        for packet in self.session.encode(code, data, response_to)[1]:
            self.notify(None, bytearray(packet))

    async def write_gatt_char(self, _char, packet, response):
        try:
            msg = self.session.feed(packet)
        except p.ProtocolError:
            return  # a real scale stays silent on a bad key
        if not msg:
            return
        self.received.append(msg)
        if msg.code == p.DEVICE_INFO:
            self.send(p.DEVICE_INFO, INFO, msg.seq)
            self.session.on_device_info(INFO)
        elif msg.code == p.PAIR:
            assert msg.data == b"0123456789abcdefabcdefbf0123456789abcdefgh\0\0"
            self.send(p.PAIR, self.pair_result, msg.seq)
        elif msg.code == p.DEVICE_STATUS:
            self.send(p.DEVICE_STATUS, b"\x00", msg.seq)
            asyncio.ensure_future(self.weigh())

    async def weigh(self):
        self.send(p.TIME1_REQ, b"")
        ts = b"\x01" + struct.pack(">I", 1700000000)
        self.send(p.RECEIVE_TIME_DP, ts + value(103, 70500))
        ts = b"\x01" + struct.pack(">I", 1700000001)
        self.send(p.RECEIVE_TIME_DP, ts + value(108, 500) + bytes([109, 1, 1, 0]))
        self.send(p.RECEIVE_DP, value(103, 82000))
        await asyncio.sleep(0.05)
        self.on_disconnect(self)


def run(factory, timeout=1):
    made = []

    def build(*args, **kwargs):
        made.append(factory(*args, **kwargs))
        return made[-1]

    async def go():
        async with ScaleClient(None, CONFIG, client_factory=build, timeout=timeout) as client:
            return await cli.print_reports(client, CONFIG, as_json=True)

    return asyncio.run(go()), made[0]


def test_weighings_are_printed(capsys):
    printed, scale = run(FakeScale)
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert printed == 2
    assert first["weight_kg"] == 70.5 and first["BR"] == 500 and first["battery"] is False
    assert first["bmi"] == 21.8 and "body_fat_pct" in first and "measured_at" in first
    assert second["weight_kg"] == 82.0 and "BR" not in second and "received_at" in second
    # The time request and all three reports were answered.
    answers = [m.code for m in scale.received if m.response_to]
    assert answers == [p.TIME1_REQ, p.RECEIVE_TIME_DP, p.RECEIVE_TIME_DP, p.RECEIVE_DP]


def test_wrong_local_key():
    class Scale(FakeScale):
        key = "wrong!"

    with pytest.raises(ScaleError, match="local_key"):
        run(Scale, timeout=0.1)


def test_pairing_refused():
    class Scale(FakeScale):
        pair_result = b"\x01"

    with pytest.raises(ScaleError, match="refused pairing"):
        run(Scale)


def test_not_a_tuya_device():
    class Scale(FakeScale):
        channel = ()

    with pytest.raises(ScaleError, match="dump"):
        run(Scale)


def test_fd50_scale_with_live_weight(capsys, monkeypatch):
    monkeypatch.setitem(
        CONFIG, "dps", {"1": "weight", "7": "body_r", "9": "realtime_data", "10": "data_identification"}
    )

    class Scale(FakeScale):
        channel = p.CHANNEL_FD50

        async def weigh(self):
            head = bytes.fromhex("000a0b0c0d000001")
            self.send(p.RECEIVE_TIME_DP_V4, head + bytes.fromhex("6553f1000902000400001b9e0a04000100"))
            self.send(p.RECEIVE_TIME_DP_V4, head + bytes.fromhex("000000020102000400001b8a07020004000001f4"))
            await asyncio.sleep(0.05)
            self.on_disconnect(self)

    printed, scale = run(Scale)
    out, err = capsys.readouterr()
    values = json.loads(out)
    assert printed == 1 and "Live: 70.7 kg" in err
    assert values["weight_kg"] == 70.5 and values["body_r"] == 500 and values["body_fat_pct"] == 15.2
    assert values["bmi"] == 21.8 and "live_weight_kg" not in values
    assert [m.code for m in scale.received if m.response_to] == [p.RECEIVE_TIME_DP_V4] * 2
