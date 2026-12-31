"""Turn raw datapoints into a measurement, plus local body estimates."""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, Optional

# Datapoint ids of the scale targeted by the reference projects. 103 (weight)
# and 109 (battery) are confirmed by their tests; the rest is inferred from
# their listed order. `ble-scale setup` replaces this with the scale's own map.
DEFAULT_DPS = {
    "101": "weightcount",
    "102": "time",
    "103": "weight",
    "104": "LResistance",
    "105": "RHR",
    "106": "LLR",
    "107": "RLR",
    "108": "BR",
    "109": "battery",
}

# "realtime_data" is the unsettled weight while someone is on the scale.
WEIGHTS = {"weight": "weight_kg", "realtime_data": "live_weight_kg"}

LABELS = {
    "weight_kg": ("Weight", "kg"),
    "body_r": ("Body resistance", "Ω"),
    "BR": ("Body resistance", "Ω"),
    "LResistance": ("Left resistance", "Ω"),
    "RHR": ("Right high resistance", "Ω"),
    "LLR": ("Left low resistance", "Ω"),
    "RLR": ("Right low resistance", "Ω"),
    "weightcount": ("Measurement count", ""),
    "battery": ("Battery status", ""),
    "time": ("Scale time", ""),
    "bmi": ("BMI", "kg/m²"),
    "fat_free_mass_kg": ("Fat-free mass (est.)", "kg"),
    "body_fat_pct": ("Body fat (est.)", "%"),
    "body_water_pct": ("Body water (est.)", "%"),
    "bmr_kcal": ("Basal metabolism (est.)", "kcal"),
}


def weight_divisor(config: dict) -> int:
    """Raw units per kg. Seen so far: grams on datapoint 103, 10 g steps on 1."""
    names = config.get("dps") or DEFAULT_DPS
    return config.get("weight_divisor") or (1000 if names.get("103") == "weight" else 100)


def name_dps(dps: Dict[int, Any], names: Dict[str, str], divisor: int) -> Dict[str, Any]:
    """Map ids to names and weights to kg. Unknown ids are kept as dp_<id>."""
    out: Dict[str, Any] = {}
    for dp_id, value in dps.items():
        name = names.get(str(dp_id), f"dp_{dp_id}")
        if name in WEIGHTS and isinstance(value, int):
            name, value = WEIGHTS[name], value / divisor
        out[name] = value
    return out


def age_on(birth: date, today: date) -> int:
    return today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))


def estimate(
    weight: Optional[float],
    resistance: Optional[float],
    profile: Optional[dict],
) -> Dict[str, float]:
    """BMI, plus body composition when the resistance looks usable.

    Fat-free mass and body water: Sun et al. 2003 (doi 10.1093/ajcn/77.2.331).
    BMR: Katch-McArdle. These are NOT Tuya's cloud formulas, so the numbers
    will differ from the app.
    """
    if not weight or not profile:
        return {}
    height = profile["height_cm"]
    out = {"bmi": round(weight / (height / 100) ** 2, 1)}
    if not isinstance(resistance, (int, float)) or not 200 <= resistance <= 1200:
        return out
    index = height**2 / resistance
    if profile["sex"] == "M":
        ffm = -10.68 + 0.65 * index + 0.26 * weight + 0.02 * resistance
        water = 1.20 + 0.45 * index + 0.18 * weight
    else:
        ffm = -9.53 + 0.69 * index + 0.17 * weight + 0.02 * resistance
        water = 3.75 + 0.45 * index + 0.11 * weight
    if not 0 < ffm < weight or not 0 < water < weight:
        return out  # outside the range the formulas are valid for
    out["fat_free_mass_kg"] = round(ffm, 1)
    out["body_fat_pct"] = round(100 * (1 - ffm / weight), 1)
    out["body_water_pct"] = round(100 * water / weight, 1)
    out["bmr_kcal"] = round(370 + 21.6 * ffm)
    return out


def format_measurement(values: Dict[str, Any]) -> str:
    kind = "measured_at" if "measured_at" in values else "received_at"
    lines = [f"── {kind.replace('_at', '')} {values[kind]} " + "─" * 20]
    known = [k for k in LABELS if k in values]
    other = [k for k in values if k not in LABELS and k != kind]
    for key in known + other:
        label, unit = LABELS.get(key, (key, ""))
        lines.append(f"  {label:<25} {values[key]} {unit}".rstrip())
    return "\n".join(lines)
