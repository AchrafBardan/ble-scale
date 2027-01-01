import stat
from datetime import date

import pytest

from ble_scale import cli, cloud, metrics

MAN = {"height_cm": 180, "sex": "M", "birth_date": "1980-06-01"}
DAY = date(2020, 6, 1)


def test_names_and_units():
    assert metrics.name_dps({103: 70500, 7: 1}, metrics.DEFAULT_DPS, 1000) == {"weight_kg": 70.5, "dp_7": 1}


def test_weight_divisor():
    assert metrics.weight_divisor({}) == 1000
    assert metrics.weight_divisor({"dps": {"1": "weight"}}) == 100
    assert metrics.weight_divisor({"dps": {"1": "weight"}, "weight_divisor": 10}) == 10


def test_estimate():
    # age 40, bmi 25: fat = 4.12 + 38.1 - 1 - 22 = 19.22 %; ffm = 81 * 0.8078 = 65.43
    # water = 0.76 * 0.95 * 65.43 / 81 = 58.3 %
    # bone = 5 % of ffm = 3.27; muscle = 62.16; protein = 100 - 19.22 - 4.04 - 58.3 = 18.4 %
    # visceral = 21.665 + 0.158 + 0.405 - 14.269 = 7.96
    assert metrics.estimate(81, 500, MAN, DAY) == {
        "bmi": 25.0, "fat_free_mass_kg": 65.4, "body_fat_pct": 19.2, "fat_mass_kg": 15.6, "muscle_mass_kg": 62.2,
        "bone_mass_kg": 3.3, "visceral_fat": 8.0, "protein_pct": 18.4, "body_water_pct": 58.3, "bmr_kcal": 1783,
    }


def test_estimate_woman():
    # fat = 3.88 + 38.625 - 1 - 12.7 = 28.8 %
    assert metrics.estimate(81, 500, {**MAN, "sex": "F"}, DAY)["body_fat_pct"] == 28.8


def test_estimate_is_steady_when_resistance_varies():
    fats = [metrics.estimate(81, r, MAN, DAY)["body_fat_pct"] for r in (350, 460)]
    assert abs(fats[0] - fats[1]) < 0.5


def test_no_body_estimates_without_birth_date():
    assert metrics.estimate(81, 500, {"height_cm": 180, "sex": "M"}, DAY) == {"bmi": 25.0}


@pytest.mark.parametrize("resistance", [None, 0, 50, 99999])
def test_unusable_resistance_gives_only_bmi(resistance):
    assert metrics.estimate(70.5, resistance, MAN, DAY) == {"bmi": 21.8}


def test_age():
    assert metrics.age_on(date(1990, 6, 2), date(2020, 6, 1)) == 29
    assert metrics.age_on(date(1990, 6, 2), date(2020, 6, 2)) == 30


def test_fetch_credentials(monkeypatch):
    def fake(region, access_id, secret, path, token=""):
        if "token?" in path:
            return {"access_token": "T"}
        assert token == "T"
        if path.endswith("/shadow/properties"):
            return {"properties": [{"dp_id": 3, "code": "weight", "value": 1}]}
        return {"uuid": "U", "local_key": "K", "name": "Scale"}

    monkeypatch.setattr(cloud, "_get", fake)
    assert cloud.fetch_credentials("eu", "id", "s", "D") == {
        "device_id": "D", "uuid": "U", "local_key": "K", "name": "Scale", "dps": {"3": "weight"},
    }


def test_config_is_private_and_roundtrips(tmp_path):
    path = tmp_path / "config.json"
    cli.save_config(path, {"device_id": "D", "uuid": "U", "local_key": "K"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert cli.load_config(path)["uuid"] == "U"


def test_missing_config_is_a_clean_error(tmp_path, capsys):
    assert cli.main(["-c", str(tmp_path / "nope.json"), "read"]) == 1
    assert "run `ble-scale setup`" in capsys.readouterr().err
