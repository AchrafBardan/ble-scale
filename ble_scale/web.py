"""Web UI and background service."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import time
from base64 import b64decode
from datetime import date
from pathlib import Path
from typing import List

import aiohttp
from aiohttp import web

from . import healthlog, metrics
from .client import ScaleClient, find_scale
from .store import Store
from .weighing import Collector, Weighing

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
RETRY_SECONDS = 60
# Restart the scan now and then, so an adapter reset cannot stall it for good.
SCAN_SECONDS = 300
# A bigger jump than this is probably someone else on the scale.
MAX_JUMP_KG = 5.0


class Service:
    def __init__(self, config: dict, store: Store):
        self.config = config
        self.store = store
        self.live = {"state": "waiting", "weight": None, "error": ""}
        self.listeners: set = set()
        self.wake_sync = asyncio.Event()
        self.http: aiohttp.ClientSession = None  # set in run()

    # -- state for the page

    def healthlog_url(self) -> str:
        return self.store.get("healthlog_url") or os.environ.get("HEALTHLOG_URL", "")

    def connected(self) -> bool:
        return bool(self.healthlog_url() and self.store.get("healthlog_token"))

    def estimates(self, reading: dict) -> dict:
        return metrics.estimate(reading["weight"], reading["resistance"], self.store.get("profile"), date.fromtimestamp(reading["time"]))

    def snapshot(self) -> dict:
        readings = self.store.readings()
        for r in readings:
            r.pop("identity")
            r.pop("deleted")
            r["estimates"] = self.estimates(r)
        return {
            "live": self.live,
            "readings": readings,
            "settings": {
                "healthlog_url": self.healthlog_url(),
                "has_token": bool(self.store.get("healthlog_token")),
                "send_body": self.store.get("send_body", False),
                "custom_metrics": self.store.get("custom_metrics", {}),
                "profile": self.store.get("profile"),
            },
            "sync_error": self.store.get("sync_error", ""),
        }

    def changed(self) -> None:
        for event in self.listeners:
            event.set()

    def set_live(self, state: str, weight=None, error: str = "") -> None:
        self.live = {"state": state, "weight": weight, "error": error}
        self.changed()

    # -- scale

    async def poll_loop(self, collector: Collector) -> None:
        while True:
            await asyncio.sleep(1)
            self.record(collector.poll(time.time()))

    def record(self, weighings: List[Weighing]) -> None:
        for weighing in weighings:
            self.record_one(weighing)

    def record_one(self, w: Weighing) -> None:
        if w.trusted and self.store.merge(w):
            self.changed()
            return
        last = self.store.last_sent_weight()
        note, sync = w.note, "pending"
        if not w.trusted:
            sync = "held"
        elif not self.connected():
            sync = "held"
        elif last is not None and abs(w.weight - last) > MAX_JUMP_KG:
            sync = "held"
            note = f"Differs more than {MAX_JUMP_KG:g} kg from the last one; is it yours?"
        self.store.add(w, sync, note)
        log.info("new weighing recorded (%s)", sync)
        self.wake_sync.set()
        self.changed()

    async def scale_loop(self) -> None:
        names = self.config.get("dps") or metrics.DEFAULT_DPS
        divisor = metrics.weight_divisor(self.config)
        error = ""
        while True:
            self.set_live("waiting", error=error)
            try:
                device = await find_scale(self.config["uuid"], self.config.get("address"), SCAN_SECONDS)
                error = ""
                if device is None:
                    continue
                self.set_live("connecting")
                collector = Collector(self.store.is_known)
                ticker = asyncio.ensure_future(self.poll_loop(collector))
                try:
                    async with ScaleClient(device, self.config) as client:
                        self.set_live("connected")
                        async for report in client.reports():
                            values = metrics.name_dps(report.dps, names, divisor)
                            self.record(collector.add(values, report.timestamp, report.serial, time.time()))
                            if "live_weight_kg" in values:
                                self.set_live("connected", values["live_weight_kg"])
                finally:
                    ticker.cancel()
                    self.record(collector.finish())
            except asyncio.CancelledError:
                raise
            except Exception as err:  # keep serving; Bluetooth errors are routine
                error = f"{type(err).__name__}: {err}"
                log.warning("scale: %s", error)
                await asyncio.sleep(5)

    # -- HealthLog

    async def sync_once(self) -> None:
        url, token = self.healthlog_url(), self.store.get("healthlog_token")
        if not url or not token:
            return
        for reading in self.store.pending():
            body = self.estimates(reading) if self.store.get("send_body", False) else {}
            outcome, message = await healthlog.send(self.http, url, token, healthlog.payload(reading, body))
            if outcome == "ok":
                outcome, message = await healthlog.send_custom(
                    self.http, url, token, reading, body, self.store.get("custom_metrics", {})
                )
                if outcome in ("missing", "refused"):  # the weighing itself is in
                    outcome, message = "ok", f"A custom metric was not accepted: {message}"
            if outcome == "ok":
                self.store.mark(reading["id"], "sent", message)
            elif outcome == "refused":
                self.store.mark(reading["id"], "failed", message)
            else:  # network or token trouble: keep it pending and try again later
                self.store.set("sync_error", message)
                log.warning(message)
                self.changed()
                return
        self.store.set("sync_error", "")
        self.changed()

    async def sync_loop(self) -> None:
        while True:
            self.wake_sync.clear()
            try:
                await self.sync_once()
            except Exception:
                log.exception("sync failed")
            try:
                await asyncio.wait_for(self.wake_sync.wait(), RETRY_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def run(self, app):
        """aiohttp cleanup context: start background work, stop it at shutdown."""
        self.http = aiohttp.ClientSession()
        self.tasks = [asyncio.ensure_future(self.scale_loop()), asyncio.ensure_future(self.sync_loop())]
        yield
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.http.close()


# -- HTTP


def parse_profile(raw) -> dict:
    height = float(raw["height_cm"])
    birth = date.fromisoformat(raw["birth_date"])
    if not 100 <= height <= 250 or raw["sex"] not in ("M", "F") or not 0 <= metrics.age_on(birth, date.today()) <= 120:
        raise ValueError
    return {"height_cm": height, "sex": raw["sex"], "birth_date": birth.isoformat()}


def parse_metric_id(text: str) -> str:
    """Accept a custom metric's page address or its bare id."""
    match = re.fullmatch(r"(?:https?://\S+/custom-metrics/)?([A-Za-z0-9_-]{8,64})(?:[/?#]\S*)?", text.strip())
    if not match:
        raise ValueError
    return match.group(1)


def make_app(service: Service, password: str = "") -> web.Application:
    routes = web.RouteTableDef()

    @web.middleware
    async def guard(request, handler):
        if password and request.path != "/healthz":
            scheme, _, blob = request.headers.get("Authorization", "").partition(" ")
            try:
                given = b64decode(blob).partition(b":")[2] if scheme.lower() == "basic" else b""
            except ValueError:
                given = b""
            if not hmac.compare_digest(given, password.encode()):
                raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="ble-scale"'})
        # Other sites cannot set this header, which stops cross-site requests.
        if request.method != "GET" and request.headers.get("X-Requested-With") != "ble-scale":
            raise web.HTTPForbidden(text="missing X-Requested-With")
        response = await handler(request)
        if not response.prepared:
            response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
            response.headers["Cache-Control"] = "no-store"
        return response

    @routes.get("/")
    async def index(_request):
        return web.FileResponse(STATIC / "index.html")

    @routes.get("/healthz")
    async def healthz(_request):
        ok = all(not t.done() for t in service.tasks)
        return web.json_response({"ok": ok}, status=200 if ok else 503)

    @routes.get("/api/events")
    async def events(request):
        response = web.StreamResponse(
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        )
        await response.prepare(request)
        event = asyncio.Event()
        service.listeners.add(event)
        try:
            while True:
                event.clear()
                await response.write(f"data: {json.dumps(service.snapshot())}\n\n".encode())
                try:
                    await asyncio.wait_for(event.wait(), 20)
                except asyncio.TimeoutError:
                    pass  # resend as a keep-alive, which also notices closed tabs
        except ConnectionError:
            pass
        finally:
            service.listeners.discard(event)
        return response

    @routes.post("/api/readings/{id:\\d+}/send")
    async def send(request):
        if not service.connected():
            raise web.HTTPBadRequest(text="Connect HealthLog first")
        if not service.store.mark(int(request.match_info["id"]), "pending"):
            raise web.HTTPNotFound(text="No such reading")
        service.wake_sync.set()
        service.changed()
        return web.json_response({})

    @routes.delete("/api/readings/{id:\\d+}")
    async def delete(request):
        if not service.store.delete(int(request.match_info["id"])):
            raise web.HTTPNotFound(text="No such reading")
        service.changed()
        return web.json_response({})

    @routes.post("/api/profile")
    async def profile(request):
        try:
            value = parse_profile(await request.json())
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest(text="Check your height (100-250 cm), birth date and sex") from None
        service.store.set("profile", value)
        service.changed()
        return web.json_response({})

    @routes.post("/api/healthlog")
    async def connect(request):
        try:
            raw = await request.json()
            url, token = str(raw["url"]).strip(), str(raw.get("token") or "").strip()
            send_body = bool(raw.get("send_body"))
            custom = {k: str(raw[k]) for k in healthlog.CUSTOM_METRICS if raw.get(k)}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise web.HTTPBadRequest(text="Invalid request") from None
        try:
            custom = {k: parse_metric_id(v) for k, v in custom.items()}
        except ValueError:
            raise web.HTTPBadRequest(text="Paste the address of a custom metric's page in HealthLog") from None
        if token and token != token.encode("ascii", "ignore").decode():
            raise web.HTTPBadRequest(text="That is not a valid token")
        if not url.startswith(("http://", "https://")):
            raise web.HTTPBadRequest(text="The address must start with http:// or https://")
        # A saved token is only ever sent to the address it was saved for.
        if not token and url != service.healthlog_url():
            raise web.HTTPBadRequest(text="Enter the token again when changing the address")
        token = token or service.store.get("healthlog_token")
        if not token:
            raise web.HTTPBadRequest(text="Enter an ingest token")
        ok, message = await healthlog.check_token(service.http, url, token)
        if not ok:
            raise web.HTTPBadRequest(text=message or "HealthLog gave an unexpected answer")
        service.store.set("healthlog_url", url)
        service.store.set("healthlog_token", token)
        service.store.set("send_body", send_body)
        service.store.set("custom_metrics", custom)
        service.wake_sync.set()
        service.changed()
        return web.json_response({})

    app = web.Application(middlewares=[guard], client_max_size=16 * 1024)
    app.add_routes(routes)
    app.router.add_static("/static", STATIC)
    app.cleanup_ctx.append(service.run)
    return app


def serve(config: dict, data: Path, host: str, port: int) -> None:
    password = os.environ.get("WEB_PASSWORD", "")
    if not password:
        log.warning("WEB_PASSWORD is not set: anyone who can reach this port can see your readings")

    async def factory():
        return make_app(Service(config, Store(data / "ble-scale.db")), password)

    web.run_app(factory(), host=host, port=port, print=None, access_log=None, shutdown_timeout=2)
