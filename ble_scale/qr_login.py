"""Fetch the BLE credentials by QR login with the normal Smart Life account.

Needs no Tuya IoT developer project or service pack. Uses the same public
client id and login as Home Assistant's Tuya integration, like the
tuya_body_fat_scale project does.
"""
from __future__ import annotations

import time
import uuid
import warnings
from typing import Any, Callable, List, Optional

from .cloud import CloudError

CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
SCHEMA = "haauthorize"
SCAN_TIMEOUT = 180
POLL_SECONDS = 2


def _sdk():
    with warnings.catch_warnings():
        # macOS system Python uses LibreSSL, which urllib3 warns about.
        warnings.simplefilter("ignore")
        import tuya_sharing
    return tuya_sharing


def show_qr(text: str) -> None:
    import qrcode

    code = qrcode.QRCode(border=2)
    code.add_data(text)
    code.print_ascii(invert=True)


def fetch_devices(
    user_code: str, show: Callable[[str], None] = show_qr, device_id: Optional[str] = None
) -> List[Any]:
    """Log in by QR code and return the account's devices, or just device_id."""
    sdk = _sdk()
    try:
        login = sdk.LoginControl()
        answer = login.qr_code(CLIENT_ID, SCHEMA, user_code)
        if not answer.get("success"):
            raise CloudError(f"Tuya refused the user code: {answer.get('msg')}")
        token = answer["result"]["qrcode"]
        show(f"tuyaSmart--qrLogin?token={token}")

        deadline = time.monotonic() + SCAN_TIMEOUT
        while True:
            ok, info = login.login_result(token, CLIENT_ID, user_code)
            if ok:
                break
            if time.monotonic() > deadline:
                raise CloudError(f"QR code was not confirmed in time ({info.get('msg')})")
            time.sleep(POLL_SECONDS)

        manager = sdk.Manager(
            CLIENT_ID,
            user_code,
            info.get("terminal_id") or uuid.uuid4().hex,
            info["endpoint"],
            {k: info.get(k) for k in ("t", "uid", "expire_time", "access_token", "refresh_token")},
        )
        try:
            if device_id:
                # Direct lookup: the home listing can leave devices out.
                return manager.device_repository.query_devices_by_ids([device_id])
            manager.update_device_cache()
            return list(manager.device_map.values())
        finally:
            try:
                manager.unload()  # log this session out again, nothing is kept
            except Exception:  # best effort: the login expires by itself
                pass
    except CloudError:
        raise
    except Exception as err:  # the SDK raises bare Exceptions and requests errors
        raise CloudError(f"Tuya login failed: {err}") from err


def to_config(device: Any) -> dict:
    if not getattr(device, "local_key", None) or not getattr(device, "uuid", None):
        raise CloudError("Tuya returned no local_key/uuid for this device")
    config = {
        "device_id": device.id,
        "uuid": device.uuid,
        "local_key": device.local_key,
        "name": device.name,
    }
    strategy = getattr(device, "local_strategy", None) or {}
    dps = {str(dp): s["status_code"] for dp, s in strategy.items() if s.get("status_code")}
    if dps:
        config["dps"] = dps
    return config
