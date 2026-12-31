import json
from types import SimpleNamespace

import pytest

from ble_scale import cli, qr_login
from ble_scale.cloud import CloudError

SCALE = SimpleNamespace(
    id="D", uuid="U", local_key="K", name="Scale", category="tzc1",
    local_strategy={103: {"status_code": "weight"}},
)
LAMP = SimpleNamespace(id="L", uuid="U2", local_key="K2", name="Lamp", category="dj")


def fake_sdk(log, accepted=True, scanned_after=2):
    class LoginControl:
        polls = 0

        def qr_code(self, client_id, schema, user_code):
            return {"success": accepted, "msg": "bad code", "result": {"qrcode": "TOK"}}

        def login_result(self, token, client_id, user_code):
            LoginControl.polls += 1
            if LoginControl.polls < scanned_after:
                return False, {"msg": "not scanned"}
            return True, {"endpoint": "https://e", "terminal_id": "T", "access_token": "A"}

    class Manager:
        def __init__(self, client_id, user_code, terminal_id, endpoint, token):
            assert (terminal_id, endpoint, token["access_token"]) == ("T", "https://e", "A")
            self.device_map = {}
            self.device_repository = SimpleNamespace(
                query_devices_by_ids=lambda ids: [d for d in (LAMP, SCALE) if d.id in ids]
            )

        def update_device_cache(self):
            self.device_map = {"L": LAMP, "D": SCALE}

        def unload(self):
            log.append("logout")

    return SimpleNamespace(LoginControl=LoginControl, Manager=Manager)


def test_login_lists_devices_and_logs_out(monkeypatch):
    log = []
    monkeypatch.setattr(qr_login, "_sdk", lambda: fake_sdk(log))
    monkeypatch.setattr(qr_login, "POLL_SECONDS", 0)
    assert qr_login.fetch_devices("code", log.append) == [LAMP, SCALE]
    assert log == ["tuyaSmart--qrLogin?token=TOK", "logout"]


def test_lookup_by_device_id(monkeypatch):
    log = []
    monkeypatch.setattr(qr_login, "_sdk", lambda: fake_sdk(log, scanned_after=1))
    assert qr_login.fetch_devices("code", log.append, "D") == [SCALE]
    assert log[-1] == "logout"


def test_refused_user_code(monkeypatch):
    monkeypatch.setattr(qr_login, "_sdk", lambda: fake_sdk([], accepted=False))
    with pytest.raises(CloudError, match="bad code"):
        qr_login.fetch_devices("code", print)


def test_never_scanned(monkeypatch):
    monkeypatch.setattr(qr_login, "_sdk", lambda: fake_sdk([], scanned_after=10**9))
    monkeypatch.setattr(qr_login, "POLL_SECONDS", 0)
    monkeypatch.setattr(qr_login, "SCAN_TIMEOUT", 0)
    with pytest.raises(CloudError, match="not confirmed"):
        qr_login.fetch_devices("code", print)


def test_setup_command_saves_chosen_device(monkeypatch, tmp_path):
    answers = iter(["code", "2"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(qr_login, "fetch_devices", lambda code, show, device_id: [LAMP, SCALE])
    path = tmp_path / "config.json"
    assert cli.main(["-c", str(path), "setup"]) == 0
    assert json.loads(path.read_text()) == {
        "device_id": "D", "uuid": "U", "local_key": "K", "name": "Scale", "dps": {"103": "weight"},
    }


def test_device_without_key():
    with pytest.raises(CloudError):
        qr_login.to_config(SimpleNamespace(id="D", name="x", uuid="", local_key=""))


def test_qr_is_drawn(capsys):
    qr_login.show_qr("tuyaSmart--qrLogin?token=TOK")
    assert len(capsys.readouterr().out.splitlines()) > 10
