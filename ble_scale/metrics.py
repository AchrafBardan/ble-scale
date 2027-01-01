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
    "fat_mass_kg": ("Fat mass (est.)", "kg"),
    "muscle_mass_kg": ("Muscle mass (est.)", "kg"),
    "bone_mass_kg": ("Bone mass (est.)", "kg"),
    "visceral_fat": ("Visceral fat rating (est.)", ""),
    "protein_pct": ("Protein (est.)", "%"),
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
    on: date,
) -> Dict[str, float]:
    """BMI, plus body composition when age and a usable resistance are known.

    Uses the formulas of Etekcity's foot-to-foot scales, as documented by
    ronnnnnnnnnnnnn/etekcity_esf551_ble. General equations such as Sun et al.
    2003 are made for hand-to-foot measurements and gave far too low and jumpy
    values here. These are NOT Tuya's formulas, so the app will differ a bit.
    """
    if not weight or not profile:
        return {}
    bmi = weight / (profile["height_cm"] / 100) ** 2
    out = {"bmi": round(bmi, 1)}
    if not profile.get("birth_date"):
        return out
    if not isinstance(resistance, (int, float)) or not 200 <= resistance <= 1200:
        return out
    age = age_on(date.fromisoformat(profile["birth_date"]), on)
    if profile["sex"] == "M":
        fat = 0.103 * age + 1.524 * bmi - 500 / resistance - 22.0
        bone_share, water_share, protein_factor = 0.05, 0.76, 1.0
    else:
        fat = 0.097 * age + 1.545 * bmi - 500 / resistance - 12.7
        bone_share, water_share, protein_factor = 0.06, 0.73, 1.05
    fat = min(max(fat, 5.0), 75.0)
    ffm = weight * (1 - fat / 100)
    fat_mass = weight - ffm
    bone = max(1.0, bone_share * ffm)
    water = water_share * (ffm - bone)
    protein = max(5.0, 100 - protein_factor * fat - 100 * (bone + water) / weight)
    if profile["sex"] == "M":
        visceral = 0.8666 * bmi + 0.0082 * fat + 0.026 * fat_mass - 14.2692
    else:
        visceral = 0.8895 * bmi + 0.0943 * fat - 0.0534 * fat_mass - 16.215
    out["fat_free_mass_kg"] = round(ffm, 1)
    out["body_fat_pct"] = round(fat, 1)
    out["fat_mass_kg"] = round(fat_mass, 1)
    out["muscle_mass_kg"] = round(ffm - bone, 1)
    out["bone_mass_kg"] = round(bone, 1)
    out["visceral_fat"] = round(min(max(visceral, 1.0), 30.0), 1)
    out["protein_pct"] = round(protein, 1)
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
