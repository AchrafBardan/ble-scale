"""Send readings to HealthLog with a measurement ingest token.

https://github.com/MBombeck/HealthLog/blob/main/docs/integrations/home-assistant.md
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=15)
MAX_PER_REQUEST = 5
# HealthLog has no fitting type for these. Its BASAL_ENERGY_BURNED is summed
# over the day, so a second weighing would double it.
CUSTOM_METRICS = ("bmr_kcal", "protein_pct")


def measured_at(reading: dict) -> str:
    return datetime.fromtimestamp(int(reading["time"]), timezone.utc).isoformat().replace("+00:00", "Z")


def payload(reading: dict, estimates: Optional[dict]) -> List[dict]:
    """HealthLog readings for one weighing."""
    when = measured_at(reading)
    values = [("WEIGHT", reading["weight"])]
    if estimates and "body_fat_pct" in estimates:
        values += [
            ("BODY_FAT", estimates["body_fat_pct"]),
            ("FAT_FREE_MASS", estimates["fat_free_mass_kg"]),
            ("TOTAL_BODY_WATER", round(estimates["body_water_pct"] * reading["weight"] / 100, 1)),
            ("FAT_MASS", estimates["fat_mass_kg"]),
            ("MUSCLE_MASS", estimates["muscle_mass_kg"]),
            ("BONE_MASS", estimates["bone_mass_kg"]),
            ("VISCERAL_FAT", estimates["visceral_fat"]),
        ]
    return [{"type": t, "value": round(v, 2), "measuredAt": when} for t, v in values]


async def send(http, url: str, token: str, rows: List[dict]) -> Tuple[str, str]:
    """Send rows in chunks. Safe to repeat: chunks already stored come back as a 409."""
    for start in range(0, len(rows), MAX_PER_REQUEST):
        outcome, message = await post(http, url, token, rows[start : start + MAX_PER_REQUEST])
        if outcome != "ok":
            return outcome, message
    return "ok", ""


async def send_custom(
    http, url: str, token: str, reading: dict, estimates: dict, metrics: Dict[str, str]
) -> Tuple[str, str]:
    """Add estimates to the user's own custom metrics, given as {estimate: metric id}."""
    for name, metric_id in metrics.items():
        if name not in estimates:
            continue
        outcome, message = await post(
            http, url, token,
            {"value": estimates[name], "measuredAt": measured_at(reading)},
            path=f"/api/custom-metrics/{metric_id}/entries",
            # Custom metrics do not refuse duplicates, so a retry needs this.
            key=f"ble-scale-{metric_id}-{int(reading['time'])}-{reading['id']}",
        )
        if outcome != "ok":
            return outcome, message
    return "ok", ""


async def post(
    http: aiohttp.ClientSession, url: str, token: str, body, path: str = "/api/measurements", key: str = ""
) -> Tuple[str, str]:
    """Returns (outcome, message); outcome is ok, retry, auth, missing or refused."""
    headers = {"Authorization": f"Bearer {token}"}
    if key:
        headers["Idempotency-Key"] = key
    try:
        async with http.post(
            f"{url.rstrip('/')}{path}",
            json=body,
            headers=headers,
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
    if status == 404:
        return "missing", f"HealthLog has nothing at that address ({message})"
    if status in (400, 422):
        return "refused", f"HealthLog refused the reading ({message})"
    return "retry", f"HealthLog error ({message})"


async def check_token(http: aiohttp.ClientSession, url: str, token: str) -> Tuple[bool, str]:
    """The token cannot read, so send an empty list: only a valid token gets as far as a 422."""
    outcome, message = await post(http, url, token, [])
    return outcome == "refused", message
