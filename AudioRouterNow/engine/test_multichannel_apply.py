"""Tests for build_multichannel_apply_plan (re-apply mapping on reconfigure)."""

import pytest

from device_config import MultichannelConfig
from menu_bar_app import build_multichannel_apply_plan


class TestBuildMultichannelApplyPlan:
    def test_disabled_returns_empty(self):
        cfg = MultichannelConfig(enabled=False, channel_mapping={1: "A"})
        assert build_multichannel_apply_plan(cfg, ["A", "B"]) == []

    def test_mapped_devices_get_their_channel(self):
        cfg = MultichannelConfig(enabled=True, channel_mapping={1: "A", 2: "B"})
        plan = build_multichannel_apply_plan(cfg, ["A", "B"])
        assert ("A", 1) in plan
        assert ("B", 2) in plan

    def test_active_unmapped_devices_are_reset_to_zero(self):
        cfg = MultichannelConfig(enabled=True, channel_mapping={3: "A"})
        plan = build_multichannel_apply_plan(cfg, ["A", "C"])
        assert ("A", 3) in plan
        assert ("C", 0) in plan

    def test_empty_mapping_resets_all_active_devices(self):
        cfg = MultichannelConfig(enabled=True, channel_mapping={})
        plan = build_multichannel_apply_plan(cfg, ["A", "B"])
        assert plan == [("A", 0), ("B", 0)]

    def test_mapped_device_not_active_is_still_reapplied(self):
        # The helper may still know the device (hot-plug lag); re-sending is
        # harmless (device_not_found is swallowed by the client).
        cfg = MultichannelConfig(enabled=True, channel_mapping={1: "GONE"})
        plan = build_multichannel_apply_plan(cfg, ["A"])
        assert ("GONE", 1) in plan
        assert ("A", 0) in plan
