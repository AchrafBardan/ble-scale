"""Command line: setup, scan, read, dump."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import sys
from datetime import date, datetime
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

from . import cloud, metrics, qr_login
from .client import ScaleClient, ScaleError, advert_of, find_scale

# A weighing arrives as several reports; print once they stop for this long.
SETTLE_SECONDS = 2.0
# Reports whose scale timestamps differ by more than this are separate weighings.
SAME_WEIGHING_SECONDS = 5.0


def status(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def load_config(path: Path) -> dict:
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError:
        raise ScaleError(f"{path} not found; run `ble-scale setup` first") from None
    except ValueError as err:
        raise ScaleError(f"{path} is not valid JSON: {err}") from None
    missing = [k for k in ("device_id", "uuid", "local_key") if not config.get(k)]
    if missing:
        raise ScaleError(f"{path} is missing: {', '.join(missing)}")
    return config


def save_config(path: Path, config: dict) -> None:
    # Holds the local_key, so keep it private to the user from the start.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(config, handle, indent=2)
        handle.write("\n")
    os.chmod(path, 0o600)


def credentials_from_iot(args) -> dict:
    access_id = os.environ.get("TUYA_ACCESS_ID") or input("Tuya Access ID: ").strip()
    secret = os.environ.get("TUYA_ACCESS_SECRET") or getpass.getpass("Tuya Access Secret: ")
    device_id = args.device_id or input("Device ID: ").strip()
    return cloud.fetch_credentials(args.region, access_id, secret.strip(), device_id)


def credentials_from_qr(args) -> dict:
    status("In the Smart Life / Tuya Smart app: Me > Settings > Account and Security > User Code")
    user_code = input("User Code: ").strip()

    def show(text: str) -> None:
        qr_login.show_qr(text)
        status("Scan this with the app (Me tab, scan icon at the top right) and confirm the login.")

    devices = qr_login.fetch_devices(user_code, show, args.device_id)
    if not devices:
        raise ScaleError("Tuya returned no such device for this Smart Life account")
    if len(devices) == 1:
        return qr_login.to_config(devices[0])
    for number, device in enumerate(devices, 1):
        status(f"  {number}. {device.name} ({getattr(device, 'product_name', '') or device.category})")
    status("Scale not listed? Press Enter, then retry with --device-id (see README).")
    choice = input("Which one is the scale? ").strip()
    if not choice.isdigit() or not 1 <= int(choice) <= len(devices):
        raise ScaleError("not a number from the list")
    return qr_login.to_config(devices[int(choice) - 1])


def cmd_setup(args) -> None:
    given = (args.height, args.birth_date, args.sex)
    if any(given) and not all(given):
        raise ScaleError("--height, --birth-date and --sex must be given together")
    config = credentials_from_iot(args) if args.iot else credentials_from_qr(args)
    if all(given):
        config["profile"] = {
            "height_cm": args.height,
            "birth_date": args.birth_date.isoformat(),
            "sex": args.sex,
        }
    save_config(args.config, config)
    status(f"Saved {args.config} for '{config['name']}'. Now run: ble-scale read")


async def cmd_scan(args) -> None:
    status(f"Scanning {args.seconds:g}s, step on the scale now...")
    found = await BleakScanner.discover(args.seconds, return_adv=True)
    shown = 0
    for device, adv in sorted(found.values(), key=lambda x: -x[1].rssi):
        info = advert_of(adv)
        if not info and not args.all:
            continue
        shown += 1
        line = f"{device.address}  {adv.rssi:>4} dBm  {adv.local_name or device.name or '-'}"
        if info:
            line += f"  [Tuya product={info.product} uuid={info.uuid} bound={info.bound}]"
        print(line)
    status(f"{shown} shown, {len(found)} BLE devices seen" + ("" if args.all else " (--all lists every one)"))


def build_measurement(dps: dict, timestamp, config: dict) -> dict:
    when = datetime.fromtimestamp(timestamp) if timestamp else datetime.now()
    # Without a scale timestamp this may be an older reading sent on connect.
    values = {"measured_at" if timestamp else "received_at": when.isoformat(sep=" ", timespec="seconds")}
    values.update(metrics.name_dps(dps, config.get("dps") or metrics.DEFAULT_DPS, metrics.weight_divisor(config)))
    profile = config.get("profile")
    if profile:
        values.update(metrics.estimate(values.get("weight_kg"), values.get("BR", values.get("body_r")), profile))
        born = date.fromisoformat(profile["birth_date"])
        values["age"] = metrics.age_on(born, when.date())
    return values


def same_weighing(a, b) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= SAME_WEIGHING_SECONDS


async def print_reports(client: ScaleClient, config: dict, as_json: bool) -> int:
    """Merge bursts of reports and print each burst; returns how many."""
    pending: dict = {}
    timestamp = None
    printed = 0

    def flush() -> None:
        nonlocal pending, printed
        if pending:
            values = build_measurement(pending, timestamp, config)
            text = json.dumps(values, ensure_ascii=False) if as_json else metrics.format_measurement(values)
            print(text, flush=True)
            printed += 1
        pending = {}

    stream = client.reports().__aiter__()
    next_report = asyncio.ensure_future(stream.__anext__())
    try:
        while True:
            done, _ = await asyncio.wait({next_report}, timeout=SETTLE_SECONDS if pending else None)
            if not done:
                flush()
                continue
            try:
                report = next_report.result()
            except StopAsyncIteration:
                flush()
                return printed
            values = build_measurement(report.dps, None, config)
            if "live_weight_kg" in values and "weight_kg" not in values:
                status(f"Live: {values['live_weight_kg']} kg")
                next_report = asyncio.ensure_future(stream.__anext__())
                continue
            if not same_weighing(timestamp, report.timestamp) or pending.keys() & report.dps.keys():
                flush()
            timestamp = report.timestamp
            pending.update(report.dps)
            next_report = asyncio.ensure_future(stream.__anext__())
    finally:
        next_report.cancel()


async def cmd_read(args) -> None:
    config = load_config(args.config)
    address = args.address or config.get("address")
    while True:
        status("Waiting for the scale, step on it...")
        device = await find_scale(config["uuid"], address)
        try:
            async with ScaleClient(device, config) as client:
                status("Connected.")
                printed = await print_reports(client, config, args.json)
        except (BleakError, asyncio.TimeoutError, ScaleError) as err:
            if args.once:
                raise
            status(f"Connection failed: {err or type(err).__name__}. Retrying.")
            await asyncio.sleep(2)
            continue
        status("Scale disconnected.")
        if args.once and printed:
            return


def cmd_serve(args) -> None:
    from . import web

    logging.getLogger("ble_scale").setLevel(logging.INFO)
    web.serve(load_config(args.config), args.data, args.host, args.port)


async def cmd_dump(args) -> None:
    """Print raw notifications: for scales that don't speak Tuya's protocol."""
    status("Waiting for the device...")
    device = await find_scale("", args.address)
    gone = asyncio.Event()
    async with BleakClient(device, disconnected_callback=lambda _c: gone.set()) as client:
        for service in client.services:
            print(f"service {service.uuid}")
            for char in service.characteristics:
                print(f"  char {char.uuid} [{', '.join(char.properties)}]")
                if {"notify", "indicate"} & set(char.properties):
                    def show(_c, data, uuid=char.uuid):
                        print(f"{datetime.now():%H:%M:%S.%f} {uuid[4:8]} {data.hex()}", flush=True)
                    try:
                        await client.start_notify(char, show)
                    except BleakError as err:
                        status(f"  cannot subscribe: {err}")
        status("Listening, Ctrl-C to stop.")
        await gone.wait()
    status("Disconnected.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ble-scale", description=__doc__)
    parser.add_argument("-c", "--config", type=Path, default=Path("config.json"))
    parser.add_argument("-v", "--verbose", action="count", default=0, help="-vv shows raw packets")
    sub = parser.add_subparsers(dest="command", required=True)

    s = sub.add_parser("setup", help="fetch the scale's BLE key with a Smart Life QR login (once)")
    s.add_argument("--iot", action="store_true", help="use a Tuya IoT project's Access ID/Secret instead")
    s.add_argument("--region", choices=sorted(cloud.ENDPOINTS), default="eu", help="only with --iot")
    s.add_argument("--device-id")
    s.add_argument("--height", type=float, metavar="CM")
    s.add_argument("--birth-date", type=date.fromisoformat, metavar="YYYY-MM-DD")
    s.add_argument("--sex", choices=("M", "F"))
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("scan", help="list nearby Tuya BLE devices")
    s.add_argument("--seconds", type=float, default=15)
    s.add_argument("--all", action="store_true", help="include non-Tuya devices")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("read", help="wait for weighings and print them")
    s.add_argument("--address", help="connect to this address instead of matching the uuid")
    s.add_argument("--json", action="store_true", help="one JSON object per line")
    s.add_argument("--once", action="store_true", help="exit after the first connection with data")
    s.set_defaults(func=cmd_read)

    s = sub.add_parser("serve", help="run the web UI and send weighings to HealthLog")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8099)
    s.add_argument("--data", type=Path, default=Path("data"), help="directory for the database")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("dump", help="print raw notifications of any BLE device")
    s.add_argument("address")
    s.set_defaults(func=cmd_dump)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    level = (logging.WARNING, logging.INFO, logging.DEBUG)[min(args.verbose, 2)]
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    logging.getLogger("ble_scale").setLevel(level)
    try:
        result = args.func(args)
        if asyncio.iscoroutine(result):
            asyncio.run(result)
    except KeyboardInterrupt:
        return 130
    except (ScaleError, cloud.CloudError, BleakError, asyncio.TimeoutError) as err:
        status(f"Error: {err or type(err).__name__}")
        return 1
    return 0
