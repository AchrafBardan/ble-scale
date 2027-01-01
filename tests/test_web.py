import asyncio
import stat
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import ble_scale.web as service_module
from ble_scale.store import Store
from ble_scale.weighing import Weighing

HEADERS = {"X-Requested-With": "ble-scale"}
T = 1_750_000_000


class HealthLog:
    """Behaves like the real endpoint for the parts we use."""

    def __init__(self):
        self.rows, self.down = [], False
        self.custom, self.custom_down = {}, False

    async def handle(self, request):
        if self.down:
            return web.json_response({"data": None, "error": "oops"}, status=503)
        if request.headers["Authorization"] != "Bearer good":
            return web.json_response({"data": None, "error": "Invalid token"}, status=401)
        body = await request.json()
        if len(body) > 5:
            return web.json_response({"data": None, "error": "Too many"}, status=422)
        if not body or any("source" in row for row in body):
            return web.json_response({"data": None, "error": "Invalid"}, status=422)
        if any(row in self.rows for row in body):
            return web.json_response({"data": None, "error": "Duplicate"}, status=409)
        self.rows += body
        return web.json_response({"data": body, "error": None}, status=201)


    async def handle_custom(self, request):
        if self.custom_down:
            return web.json_response({"data": None, "error": "oops"}, status=503)
        if request.match_info["id"] != "metric-bmr-1":
            return web.json_response({"data": None, "error": "Custom metric not found"}, status=404)
        self.custom[request.headers["Idempotency-Key"]] = (await request.json())["value"]
        return web.json_response({"data": {}, "error": None}, status=201)


def scenario(tmp_path, monkeypatch, steps, password=""):
    async def no_scale(*_args):
        await asyncio.sleep(3600)

    monkeypatch.setattr(service_module, "find_scale", no_scale)

    async def go():
        fake = HealthLog()
        upstream = web.Application()
        upstream.router.add_post("/api/measurements", fake.handle)
        upstream.router.add_post("/api/custom-metrics/{id}/entries", fake.handle_custom)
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


def test_body_estimates_and_custom_metrics(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "RETRY_SECONDS", 0.05)
    page = "https://health.example/custom-metrics/metric-bmr-1?x=1"

    async def steps(service, client, fake, url):
        service.store.set("profile", {"height_cm": 180, "sex": "M", "birth_date": "1980-06-01"})
        await connect(client, url)
        weigh(service, 81.0, T, resistance=500)
        await settle(service, "sent")
        assert [r["type"] for r in fake.rows] == ["WEIGHT"] and fake.custom == {}  # opt-in

        assert (await connect(client, url, send_body=True, bmr_kcal="not a link")).status == 400
        fake.custom_down = True  # fails after the measurements are in, so everything is repeated
        assert (await connect(client, url, send_body=True, bmr_kcal=page, protein_pct="unknown-metric")).status == 200
        weigh(service, 81.0, T + 100, resistance=500)
        await asyncio.sleep(0.15)
        assert service.store.readings()[0]["sync"] == "pending"
        fake.custom_down = False
        await settle(service, "sent")
        assert [r["type"] for r in fake.rows[1:]] == [
            "WEIGHT", "BODY_FAT", "FAT_FREE_MASS", "TOTAL_BODY_WATER", "FAT_MASS", "MUSCLE_MASS", "BONE_MASS", "VISCERAL_FAT",
        ]
        assert len(fake.custom) == 1 and 1700 < next(iter(fake.custom.values())) < 1800
        assert "custom metric" in service.store.readings()[0]["sync_error"]  # the unknown one is reported

    scenario(tmp_path, monkeypatch, steps)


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
