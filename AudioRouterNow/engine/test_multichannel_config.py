"""
Tests for MultichannelConfig and related functions in device_config.py.

Run:  cd AudioRouterNow/engine && python3 -m pytest test_multichannel_config.py -v
"""

import json
import os
import tempfile
from pathlib import Path
from unittest import mock

import pytest

import device_config as dc


@pytest.fixture(autouse=True)
def _isolate_config(tmp_path, monkeypatch):
    """Redirect all config files to a temp directory for test isolation."""
    monkeypatch.setattr(dc, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(dc, "DEVICES_FILE", tmp_path / "devices.json")
    monkeypatch.setattr(dc, "MULTICHANNEL_FILE", tmp_path / "multichannel.json")
    yield tmp_path


# ── MultichannelConfig dataclass ─────────────────────────────────────────

class TestMultichannelConfig:
    def test_defaults(self):
        mc = dc.MultichannelConfig()
        assert mc.enabled is False
        assert mc.layout == "5.1"
        assert mc.channel_mapping == {}

    def test_default_channel_mapping_is_none_becomes_empty_dict(self):
        """Passing channel_mapping=None should produce {}."""
        mc = dc.MultichannelConfig(channel_mapping=None)
        assert mc.channel_mapping == {}

    def test_with_updates_creates_new_instance(self):
        mc1 = dc.MultichannelConfig()
        mc2 = mc1.with_updates(enabled=True, layout="7.1")
        assert mc1.enabled is False
        assert mc2.enabled is True
        assert mc2.layout == "7.1"
        assert mc1 is not mc2

    def test_with_updates_preserves_existing_fields(self):
        mc1 = dc.MultichannelConfig(enabled=True, layout="7.1", channel_mapping={1: "dev-a"})
        mc2 = mc1.with_updates(layout="5.1")
        assert mc2.enabled is True
        assert mc2.layout == "5.1"
        assert mc2.channel_mapping == {1: "dev-a"}

    def test_with_updates_channel_mapping(self):
        mc = dc.MultichannelConfig()
        mc2 = mc.with_updates(channel_mapping={1: "spk-l", 2: "spk-r"})
        assert mc2.channel_mapping == {1: "spk-l", 2: "spk-r"}

    def test_channel_mapping_int_keys(self):
        """Channel numbers must be int, not str."""
        mc = dc.MultichannelConfig(channel_mapping={1: "a", 2: "b", 3: "c", 4: "d", 5: "e", 6: "f"})
        assert all(isinstance(k, int) for k in mc.channel_mapping)


# ── save / load round-trip ───────────────────────────────────────────────

class TestMultichannelPersistence:
    def test_save_then_load_round_trip(self):
        original = dc.MultichannelConfig(
            enabled=True,
            layout="7.1",
            channel_mapping={1: "front-left", 2: "front-right", 3: "center",
                             4: "sub", 5: "rear-left", 6: "rear-right",
                             7: "side-left", 8: "side-right"},
        )
        dc.save_multichannel_config(original)
        loaded = dc.load_multichannel_config()
        assert loaded.enabled == original.enabled
        assert loaded.layout == original.layout
        assert loaded.channel_mapping == original.channel_mapping

    def test_load_when_no_file_returns_defaults(self):
        loaded = dc.load_multichannel_config()
        assert loaded.enabled is False
        assert loaded.layout == "5.1"
        assert loaded.channel_mapping == {}

    def test_json_keys_are_strings_on_disk(self):
        """Verify that int keys are serialized as strings in JSON."""
        mc = dc.MultichannelConfig(channel_mapping={1: "a", 6: "b"})
        dc.save_multichannel_config(mc)
        raw = json.loads(dc.MULTICHANNEL_FILE.read_text())
        assert "1" in raw["channel_mapping"]
        assert "6" in raw["channel_mapping"]
        assert 1 not in raw["channel_mapping"]

    def test_load_corrupted_json_returns_defaults(self):
        dc.MULTICHANNEL_FILE.write_text("{bad json!!")
        loaded = dc.load_multichannel_config()
        assert loaded.enabled is False

    def test_load_missing_fields_uses_defaults(self):
        dc.MULTICHANNEL_FILE.write_text('{"enabled": true}')
        loaded = dc.load_multichannel_config()
        assert loaded.enabled is True
        assert loaded.layout == "5.1"
        assert loaded.channel_mapping == {}

    def test_save_creates_directory_if_missing(self, tmp_path, monkeypatch):
        subdir = tmp_path / "deep" / "nested"
        monkeypatch.setattr(dc, "CONFIG_DIR", subdir)
        monkeypatch.setattr(dc, "MULTICHANNEL_FILE", subdir / "multichannel.json")
        mc = dc.MultichannelConfig(enabled=True)
        dc.save_multichannel_config(mc)
        assert (subdir / "multichannel.json").exists()


# ── DeviceConfigManager multichannel integration ─────────────────────────

class TestDeviceConfigManagerMultichannel:
    def test_get_multichannel_default(self):
        mgr = dc.DeviceConfigManager()
        mc = mgr.get_multichannel()
        assert mc.enabled is False
        assert mc.channel_mapping == {}

    def test_update_multichannel_persists(self):
        mgr = dc.DeviceConfigManager()
        mgr.update_multichannel(enabled=True, layout="7.1")
        mc = mgr.get_multichannel()
        assert mc.enabled is True
        assert mc.layout == "7.1"

    def test_update_multichannel_survives_reload(self):
        mgr1 = dc.DeviceConfigManager()
        mgr1.update_multichannel(enabled=True, channel_mapping={1: "dev-a", 4: "sub"})

        # Simulate app restart — fresh instance reads from disk
        mgr2 = dc.DeviceConfigManager()
        mc = mgr2.get_multichannel()
        assert mc.enabled is True
        assert mc.channel_mapping == {1: "dev-a", 4: "sub"}

    def test_update_multichannel_returns_updated_config(self):
        mgr = dc.DeviceConfigManager()
        result = mgr.update_multichannel(enabled=True)
        assert result.enabled is True
        assert isinstance(result, dc.MultichannelConfig)


# ── Edge cases ───────────────────────────────────────────────────────────

class TestEdgeCases:
    def test_channel_mapping_with_zero_key(self):
        """Channel 0 should work (though unusual)."""
        mc = dc.MultichannelConfig(channel_mapping={0: "dev"})
        dc.save_multichannel_config(mc)
        loaded = dc.load_multichannel_config()
        assert loaded.channel_mapping == {0: "dev"}

    def test_empty_channel_mapping_round_trip(self):
        mc = dc.MultichannelConfig(enabled=True, channel_mapping={})
        dc.save_multichannel_config(mc)
        loaded = dc.load_multichannel_config()
        assert loaded.enabled is True
        assert loaded.channel_mapping == {}

    def test_layout_invalid_value_preserved(self):
        """Invalid layout values should be preserved (not validated)."""
        mc = dc.MultichannelConfig(layout="9.1")
        dc.save_multichannel_config(mc)
        loaded = dc.load_multichannel_config()
        assert loaded.layout == "9.1"

    def test_device_config_manager_multichannel_independent_of_devices(self):
        """Multichannel config should not interfere with per-device config."""
        mgr = dc.DeviceConfigManager()
        mgr.update("dev-1", name="Speaker A", volume=0.8)
        mgr.update_multichannel(enabled=True, channel_mapping={1: "dev-1"})

        assert mgr.get("dev-1").name == "Speaker A"
        assert mgr.get_multichannel().channel_mapping == {1: "dev-1"}
