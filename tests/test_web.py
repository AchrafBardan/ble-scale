import asyncio
import stat
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import ble_scale.web as service_module
from ble_scale import healthlog
from ble_scale.store import Store
from ble_scale.weighing import Weighing

HEADERS = {"X-Requested-With": "ble-scale"}
T = 1_750_000_000


class HealthLog:
    """Behaves like the real endpoint for the parts we use."""

    def __init__(self):
        self.rows, self.down = [], False

    async def handle(self, request):
        if self.down:
            return web.json_response({"data": None, "error": "oops"}, status=503)
        if request.headers["Authorization"] != "Bearer good":
            return web.json_response({"data": None, "error": "Invalid token"}, status=401)
        body = await request.json()
        if not body or any("source" in row for row in body):
            return web.json_response({"data": None, "error": "Invalid"}, status=422)
        if any(row in self.rows for row in body):
            return web.json_response({"data": None, "error": "Duplicate"}, status=409)
        self.rows += body
        return web.json_response({"data": body, "error": None}, status=201)


def scenario(tmp_path, monkeypatch, steps, password=""):
    async def no_scale(*_args):
        await asyncio.sleep(3600)

    monkeypatch.setattr(service_module, "find_scale", no_scale)

    async def go():
        fake = HealthLog()
        upstream = web.Application()
        upstream.router.add_post("/api/measurements", fake.handle)
        async with TestServer(upstream) as hl:
            service = service_module.Service({"uuid": "u"}, Store(tmp_path / "data" / "t.db"))
            app = service_module.make_app(service, password)
            async with TestClient(TestServer(app)) as client:
                await asyncio.wait_for(steps(service, client, fake, str(hl.make_url(""))), 10)

    asyncio.run(go())


def weigh(service, weight, at=T, resistance=None, trusted=True):
    service.record([Weighing(f"{at}:{weight}", at, weight, resistance, trusted, "")])


async def settle(service, state, index=0):
    for _ in range(200):
        if service.store.readings()[index]["sync"] == state:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(service.store.readings())


async def connect(client, url, token="good", **extra):
    return await client.post("/api/healthlog", json={"url": url, "token": token, **extra}, headers=HEADERS)


def test_weighings_reach_healthlog(tmp_path, monkeypatch):
    async def steps(service, client, fake, url):
        weigh(service, 70.0, T)  # before connecting: kept, not sent
        assert (await connect(client, url, "bad")).status == 400
        assert not service.connected()
        assert (await connect(client, url)).status == 200
        assert fake.rows == []
        weigh(service, 70.4, T + 100, resistance=500)
        await settle(service, "sent")
        assert fake.rows == [{"type": "WEIGHT", "value": 70.4, "measuredAt": "2025-06-15T15:08:20Z"}]
        assert service.store.readings()[1]["sync"] == "held"
        # Sending the first one by hand works too.
        first = service.store.readings()[1]["id"]
        assert (await client.post(f"/api/readings/{first}/send", headers=HEADERS)).status == 200
        await settle(service, "sent", 1)
        assert len(fake.rows) == 2

    scenario(tmp_path, monkeypatch, steps)


def test_doubtful_weighings_are_held(tmp_path, monkeypatch):
    async def steps(service, client, fake, url):
        await connect(client, url)
        weigh(service, 70.0, T)
        await settle(service, "sent")
        weigh(service, 50.0, T + 100)
        weigh(service, 70.1, T + 200, trusted=False)
        await asyncio.sleep(0.1)
        assert [r["sync"] for r in service.store.readings()] == ["held", "held", "sent"]
        assert "is it yours" in service.store.readings()[1]["note"]
        assert len(fake.rows) == 1

    scenario(tmp_path, monkeypatch, steps)


def test_outage_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "RETRY_SECONDS", 0.05)

    async def steps(service, client, fake, url):
        await connect(client, url)
        fake.down = True
        weigh(service, 70.0)
        await asyncio.sleep(0.1)
        assert service.store.readings()[0]["sync"] == "pending"
        assert "503" in service.snapshot()["sync_error"]
        fake.down = False
        await settle(service, "sent")
        assert service.snapshot()["sync_error"] == "" and len(fake.rows) == 1

    scenario(tmp_path, monkeypatch, steps)


def test_late_result_completes_the_live_reading(tmp_path, monkeypatch):
    async def steps(service, client, fake, url):
        weigh(service, 70.1, T)
        weigh(service, 70.3, T + 5, resistance=450)
        readings = service.store.readings()
        assert [(r["weight"], r["resistance"]) for r in readings] == [(70.1, 450)]

    scenario(tmp_path, monkeypatch, steps)


def test_body_estimates_are_opt_in():
    reading = {"time": T, "weight": 70.5}
    estimates = {"bmi": 21.8, "body_fat_pct": 15.2, "fat_free_mass_kg": 59.8, "body_water_pct": 61.1}
    assert [r["type"] for r in healthlog.payload(reading, None)] == ["WEIGHT"]
    assert [(r["type"], r["value"]) for r in healthlog.payload(reading, estimates)] == [
        ("WEIGHT", 70.5), ("BODY_FAT", 15.2), ("FAT_FREE_MASS", 59.8), ("TOTAL_BODY_WATER", 43.1),
    ]


def test_token_stays_private(tmp_path, monkeypatch):
    async def steps(service, client, fake, url):
        await connect(client, url)
        async with client.get("/api/events") as events:
            line = (await events.content.readline()).decode()
        assert '"has_token": true' in line and "good" not in line
        # The saved token must not be sendable to another address.
        assert (await connect(client, "http://evil.example", token="")).status == 400
        assert stat.S_IMODE((tmp_path / "data" / "t.db").stat().st_mode) == 0o600

    scenario(tmp_path, monkeypatch, steps)


def test_password_and_cross_site_guard(tmp_path, monkeypatch):
    import aiohttp

    async def steps(service, client, fake, url):
        assert (await client.get("/healthz")).status == 200
        for auth in (None, aiohttp.BasicAuth("x", "wrong")):
            assert (await client.get("/", auth=auth)).status == 401
        auth = aiohttp.BasicAuth("anyone", "s3cret")
        assert (await client.get("/", auth=auth)).status == 200
        assert (await client.get("/static/app.js", auth=auth)).status == 200
        profile = {"height_cm": 180, "sex": "M", "birth_date": "1980-06-01"}
        assert (await client.post("/api/profile", json=profile, auth=auth)).status == 403
        assert (await client.post("/api/profile", json=profile, auth=auth, headers=HEADERS)).status == 200
        assert (await client.post("/api/profile", json={**profile, "height_cm": 9}, auth=auth, headers=HEADERS)).status == 400

    scenario(tmp_path, monkeypatch, steps, password="s3cret")


def test_deleted_reading_does_not_come_back(tmp_path, monkeypatch):
    async def steps(service, client, fake, url):
        weigh(service, 70.0)
        reading = service.store.readings()[0]["id"]
        assert (await client.delete(f"/api/readings/{reading}", headers=HEADERS)).status == 200
        assert service.store.readings() == [] and service.store.is_known(f"{T}:70.0")

    scenario(tmp_path, monkeypatch, steps)
