"""One-time lookup of the scale's BLE credentials in the Tuya cloud.

Tuya BLE traffic is encrypted with a local_key that only the cloud hands out.
Request signing is the same as in the reference projects.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request

ENDPOINTS = {
    "eu": "https://openapi.tuyaeu.com",
    "us": "https://openapi.tuyaus.com",
    "cn": "https://openapi.tuyacn.com",
    "in": "https://openapi.tuyain.com",
}


class CloudError(Exception):
    pass


def sign(access_id: str, secret: str, t: str, path: str, token: str = "") -> str:
    to_sign = "\n".join(("GET", hashlib.sha256(b"").hexdigest(), "", path))
    message = access_id + token + t + to_sign
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest().upper()


def _get(region: str, access_id: str, secret: str, path: str, token: str = "") -> dict:
    t = str(int(time.time() * 1000))
    headers = {
        "client_id": access_id,
        "sign": sign(access_id, secret, t, path, token),
        "t": t,
        "sign_method": "HMAC-SHA256",
    }
    if token:
        headers["access_token"] = token
    request = urllib.request.Request(ENDPOINTS[region] + path, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = json.load(response)
    except (urllib.error.URLError, OSError, ValueError) as err:
        raise CloudError(f"Tuya cloud request failed: {err}") from err
    if not body.get("success"):
        raise CloudError(f"Tuya cloud error {body.get('code')}: {body.get('msg')}")
    return body["result"]


def fetch_credentials(region: str, access_id: str, secret: str, device_id: str) -> dict:
    token = _get(region, access_id, secret, "/v1.0/token?grant_type=1")["access_token"]
    device = _get(region, access_id, secret, f"/v1.0/devices/{device_id}", token)
    if not device.get("local_key") or not device.get("uuid"):
        raise CloudError("the cloud returned no local_key/uuid for this device")
    config = {
        "device_id": device_id,
        "uuid": device["uuid"],
        "local_key": device["local_key"],
        "name": device.get("name"),
    }
    try:
        shadow = _get(
            region, access_id, secret, f"/v2.0/cloud/thing/{device_id}/shadow/properties", token
        )
    except CloudError as err:
        print(f"Note: could not read the datapoint map, using defaults ({err})")
        return config
    dps = {str(x["dp_id"]): x["code"] for x in shadow.get("properties", []) if "dp_id" in x}
    if dps:
        config["dps"] = dps
    return config
