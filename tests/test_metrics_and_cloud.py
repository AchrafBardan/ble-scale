import stat
from datetime import date

import pytest

from ble_scale import cli, cloud, metrics

MAN = {"height_cm": 180, "sex": "M"}


def test_names_and_units():
    assert metrics.name_dps({103: 70500, 7: 1}, metrics.DEFAULT_DPS, 1000) == {"weight_kg": 70.5, "dp_7": 1}


def test_weight_divisor():
    assert metrics.weight_divisor({}) == 1000
    assert metrics.weight_divisor({"dps": {"1": "weight"}}) == 100
    assert metrics.weight_divisor({"dps": {"1": "weight"}, "weight_divisor": 10}) == 10


def test_estimate():
    # index 64.8: ffm = -10.68+42.12+18.33+10 = 59.77; water = 1.2+29.16+12.69 = 43.05
    assert metrics.estimate(70.5, 500, MAN) == {
        "bmi": 21.8,
        "fat_free_mass_kg": 59.8,
        "body_fat_pct": 15.2,
        "body_water_pct": 61.1,
        "bmr_kcal": 1661,
    }


@pytest.mark.parametrize("resistance", [None, 0, 50, 99999])
def test_unusable_resistance_gives_only_bmi(resistance):
    assert metrics.estimate(70.5, resistance, MAN) == {"bmi": 21.8}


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
