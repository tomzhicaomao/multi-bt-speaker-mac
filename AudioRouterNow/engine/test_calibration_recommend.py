"""Tests for the calibration recommendation math (delay compensation direction)."""

import sys
import types
from types import SimpleNamespace

import pytest

import calibration as cal
import run_calibration_cli


class TestComputeRecommendedDelays:
    """The helper can only delay a signal — the SLOWEST speaker keeps delay 0
    and every faster one is delayed by its head start."""

    def test_slowest_zero_fastest_delayed(self):
        medians = {"wired": 5.0, "bt_a": 200.0, "bt_b": 150.0}
        assert cal.compute_recommended_delays(medians) == {
            "wired": 195, "bt_a": 0, "bt_b": 50,
        }

    def test_all_equal_no_delay(self):
        assert cal.compute_recommended_delays({"a": 100.0, "b": 100.0}) == {"a": 0, "b": 0}

    def test_clamps_at_max_delay(self):
        medians = {"fast": 0.0, "slow": 1000.0}
        assert cal.compute_recommended_delays(medians, max_delay_ms=500) == {
            "fast": 500, "slow": 0,
        }

    def test_rounds_to_ms(self):
        assert cal.compute_recommended_delays({"a": 5.4, "b": 10.0}) == {"a": 5, "b": 0}

    def test_empty(self):
        assert cal.compute_recommended_delays({}) == {}


class TestCliComputeRecommendations:
    def test_same_semantics_as_engine(self):
        medians = {"wired": 5.0, "bt": 200.0}
        assert run_calibration_cli.compute_recommendations(medians) == {"wired": 195, "bt": 0}

    def test_clamps(self):
        medians = {"a": 0.0, "b": 900.0}
        assert run_calibration_cli.compute_recommendations(medians) == {"a": 500, "b": 0}


def _fake_deps():
    """CalibrationEngine lazily imports numpy/sounddevice. Only provide a fake
    sounddevice when the real one is missing — NEVER fake numpy, since pytest
    itself relies on the real numpy (np.isscalar etc.)."""
    try:
        import numpy  # noqa: F401
    except ImportError:
        sys.modules.setdefault("numpy", types.ModuleType("numpy"))
    try:
        import sounddevice  # noqa: F401
    except ImportError:
        sys.modules.setdefault("sounddevice", types.ModuleType("sounddevice"))


class TestCalibrationRunnerFlow:
    """End-to-end report building with mocked measurement: the reference must
    ALSO get a recommendation (it may be the fastest device)."""

    def test_report_includes_all_devices_with_slowest_based_delays(self, monkeypatch):
        _fake_deps()

        arrivals = {"wired": 0.005, "bt": 0.200}  # seconds

        class FakeHelper:
            def get_status(self):
                return {"active": [{"uid": "wired"}, {"uid": "bt"}]}

        class FakeDevMgr:
            def get_output_devices(self):
                return [SimpleNamespace(uid="wired", name="有线"),
                        SimpleNamespace(uid="bt", name="蓝牙")]

        runner = cal.CalibrationEngine(
            FakeHelper(), FakeDevMgr(), 48000,
        )
        calls = []

        def fake_measure(uid, chirp, silence_before, silence_after):
            calls.append(uid)
            return arrivals[uid]

        monkeypatch.setattr(runner, "_measure_arrival", fake_measure)

        report = runner.run(num_measurements=3)
        assert report.success is True
        assert report.error is None
        assert set(report.results.keys()) == {"wired", "bt"}
        # wired is the fastest → must be delayed by 195ms; bt (slowest) → 0
        assert report.results["wired"].recommended_delay_ms == 195
        assert report.results["bt"].recommended_delay_ms == 0
        assert report.results["bt"].relative_delay_ms == pytest.approx(195.0)
        assert report.results["wired"].relative_delay_ms == pytest.approx(0.0)
        # 3 measurements per device, 2 devices
        assert calls.count("wired") == 3
        assert calls.count("bt") == 3

    def test_runner_reports_error_when_reference_not_detected(self, monkeypatch):
        _fake_deps()

        class FakeHelper:
            def get_status(self):
                return {"active": [{"uid": "a"}, {"uid": "b"}]}

        class FakeDevMgr:
            def get_output_devices(self):
                return [SimpleNamespace(uid="a", name="A"),
                        SimpleNamespace(uid="b", name="B")]

        runner = cal.CalibrationEngine(FakeHelper(), FakeDevMgr(),
                                       sample_rate=48000)
        monkeypatch.setattr(runner, "_measure_arrival", lambda *a, **k: None)
        report = runner.run(num_measurements=2)
        assert report.success is False
        assert "未检测到信号" in (report.error or "")

    def test_runner_requires_two_active_devices(self, monkeypatch):
        _fake_deps()

        class FakeHelper:
            def get_status(self):
                return {"active": [{"uid": "a"}]}

        class FakeDevMgr:
            def get_output_devices(self):
                return [SimpleNamespace(uid="a", name="A")]

        runner = cal.CalibrationEngine(FakeHelper(), FakeDevMgr(),
                                       sample_rate=48000)
        report = runner.run()
        assert "至少 2 个" in (report.error or "")
