"""Send readings to HealthLog with a measurement ingest token.

https://github.com/MBombeck/HealthLog/blob/main/docs/integrations/home-assistant.md
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional, Tuple

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=15)


def payload(reading: dict, estimates: Optional[dict]) -> List[dict]:
    """HealthLog readings for one weighing; it accepts at most five at once."""
    when = datetime.fromtimestamp(int(reading["time"]), timezone.utc).isoformat().replace("+00:00", "Z")
    values = [("WEIGHT", reading["weight"])]
    if estimates and "body_fat_pct" in estimates:
        values += [
            ("BODY_FAT", estimates["body_fat_pct"]),
            ("FAT_FREE_MASS", estimates["fat_free_mass_kg"]),
            ("TOTAL_BODY_WATER", round(estimates["body_water_pct"] * reading["weight"] / 100, 1)),
        ]
    return [{"type": t, "value": round(v, 2), "measuredAt": when} for t, v in values]


async def post(http: aiohttp.ClientSession, url: str, token: str, body: list) -> Tuple[str, str]:
    """Returns (outcome, message); outcome is ok, retry, auth or refused."""
    try:
        async with http.post(
            f"{url.rstrip('/')}/api/measurements",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT,
            allow_redirects=False,
        ) as response:
            status = response.status
            try:
                message = str((await response.json()).get("error") or "")
            except (ValueError, AttributeError, aiohttp.ClientError):
                message = ""
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as err:
        return "retry", f"HealthLog is unreachable: {type(err).__name__}"
    except Exception as err:  # asyncio.TimeoutError is separate before Python 3.11
        return "retry", f"HealthLog did not answer: {type(err).__name__}"
    message = f"HTTP {status} {message}".strip()
    if status in (200, 201, 409):  # 409: this exact reading is already there
        return "ok", ""
    if status in (401, 403):
        return "auth", f"HealthLog rejected the token ({message})"
    if status in (400, 422):
        return "refused", f"HealthLog refused the reading ({message})"
    return "retry", f"HealthLog error ({message})"


async def check_token(http: aiohttp.ClientSession, url: str, token: str) -> Tuple[bool, str]:
    """The token cannot read, so send an empty list: only a valid token gets as far as a 422."""
    outcome, message = await post(http, url, token, [])
    return outcome == "refused", message
