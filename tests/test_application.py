import json
from unittest.mock import Mock

import pytest

from cfmg_sign import __main__ as application
from cfmg_sign.config import ConfigError, load_settings
from cfmg_sign.controller import HuiduController
from cfmg_sign.native_c08l import NativeC08LController
from cfmg_sign.sdk1 import Sdk1Controller


@pytest.mark.parametrize("probe_only", [False, True])
def test_native_factory_uses_configured_identity_and_forces_probes_read_only(tmp_path, monkeypatch, probe_only):
    path = tmp_path / "options.json"
    path.write_text(json.dumps({
        "sign_ip": "10.10.0.42", "sign_port": 19527, "controller_protocol": "c08l_native",
        "writes_enabled": True, "expected_model": "C08L", "expected_firmware": "7.11.5.0",
        "expected_device_id": "test-card", "connection_timeout": 3.0, "connection_retries": 1,
    }))
    constructor = Mock(wraps=NativeC08LController)
    monkeypatch.setattr(application, "NativeC08LController", constructor)

    controller = application._create_controller(load_settings(path), probe_only=probe_only)

    assert type(controller) is NativeC08LController
    constructor.assert_called_once_with(
        "10.10.0.42", 19527, timeout=3.0, retries=1, write_enabled=not probe_only,
        expected_model="C08L", expected_firmware="7.11.5.0", expected_device_id="test-card",
    )


@pytest.mark.parametrize(("protocol", "controller_type"), [("sdk2", HuiduController), ("sdk1", Sdk1Controller)])
def test_existing_protocols_use_their_own_controllers(tmp_path, protocol, controller_type):
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"sign_ip": "10.10.0.42", "controller_protocol": protocol}))
    assert type(application._create_controller(load_settings(path), probe_only=False)) is controller_type


@pytest.mark.parametrize("options", [{}, {"sign_ip": ""}])
def test_options_require_the_users_controller_address(tmp_path, options):
    path = tmp_path / "options.json"
    path.write_text(json.dumps(options))
    with pytest.raises(ConfigError, match="Set sign_ip"):
        load_settings(path)
