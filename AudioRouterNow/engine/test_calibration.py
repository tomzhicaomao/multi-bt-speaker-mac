"""
Tests for calibration.py signal processing functions.

Run:  cd AudioRouterNow/engine && python3 -m pytest test_calibration.py -v
"""

import math
import pytest
from calibration import generate_chirp, generate_silence, _bandpass_filter


class TestSignalGeneration:
    def test_chirp_length(self):
        sr = 48000
        dur = 2.0
        chirp = generate_chirp(duration_s=dur, sample_rate=sr)
        assert len(chirp) == int(sr * dur)

    def test_chirp_amplitude_range(self):
        chirp = generate_chirp(amplitude=0.5)
        assert all(-1.0 <= s <= 1.0 for s in chirp)

    def test_chirp_fade_in_out(self):
        chirp = generate_chirp(duration_s=1.0, sample_rate=48000, amplitude=1.0)
        # First and last samples should be near zero (fade)
        assert abs(chirp[0]) < 0.01
        assert abs(chirp[-1]) < 0.01

    def test_silence_length(self):
        sil = generate_silence(0.5, 48000)
        assert len(sil) == 24000
        assert all(s == 0.0 for s in sil)

    def test_chirp_not_all_zeros(self):
        chirp = generate_chirp()
        assert any(abs(s) > 0.01 for s in chirp[len(chirp)//4:3*len(chirp)//4])


class TestBandpassFilter:
    def test_preserves_length(self):
        samples = [math.sin(2 * math.pi * 1000 * i / 48000) for i in range(4800)]
        filtered = _bandpass_filter(samples, 48000)
        assert len(filtered) == len(samples)

    def test_passes_1khz(self):
        """1kHz signal should pass through 400-9000Hz bandpass."""
        sr = 48000
        n = 4800
        signal = [math.sin(2 * math.pi * 1000 * i / sr) for i in range(n)]
        filtered = _bandpass_filter(signal, sr, 400, 9000)
        # Energy should be preserved (not attenuated to zero)
        energy_in = sum(s**2 for s in signal[n//2:])
        energy_out = sum(s**2 for s in filtered[n//2:])
        assert energy_out > energy_in * 0.1  # at least 10% energy preserved

    def test_attenuates_50hz(self):
        """50Hz signal should be attenuated by highpass at 400Hz."""
        sr = 48000
        n = 48000
        signal = [math.sin(2 * math.pi * 50 * i / sr) for i in range(n)]
        filtered = _bandpass_filter(signal, sr, 400, 9000)
        # Energy should be significantly reduced
        energy_in = sum(s**2 for s in signal[n//2:])
        energy_out = sum(s**2 for s in filtered[n//2:])
        assert energy_out < energy_in * 0.5   # at least 50% attenuation


class TestGCCPHAT:
    """Test GCC-PHAT with synthetic signals where the delay is known."""

    def test_known_delay_detection(self):
        """Create two signals with a known delay and verify detection."""
        import numpy as np
        from calibration import _gcc_phat

        sr = 48000
        delay_samples = 500  # ~10.4ms
        n = 9600

        # Create a chirp-like signal
        t = np.linspace(0, n/sr, n, endpoint=False)
        signal = np.sin(2 * np.pi * 1000 * t) * np.exp(-t * 2)

        # Reference: same signal
        ref = signal.copy()

        # Delayed: shift by delay_samples
        delayed = np.zeros_like(signal)
        if delay_samples < n:
            delayed[delay_samples:] = signal[:-delay_samples] if delay_samples > 0 else signal

        # Detect
        detected_delay = _gcc_phat(delayed.tolist(), ref.tolist(), sr, max_delay_s=0.05)
        expected_delay = delay_samples / sr

        # Should be within 1 sample
        assert abs(detected_delay - expected_delay) < 2.0 / sr, \
            f"Expected ~{expected_delay*1000:.2f}ms, got {detected_delay*1000:.2f}ms"

    def test_zero_delay(self):
        """Same signal should give ~0 delay."""
        import numpy as np
        from calibration import _gcc_phat

        sr = 48000
        n = 4800
        t = np.linspace(0, n/sr, n, endpoint=False)
        signal = np.sin(2 * np.pi * 2000 * t).tolist()

        delay = _gcc_phat(signal, signal, sr, max_delay_s=0.05)
        assert abs(delay) < 2.0 / sr, f"Zero delay expected, got {delay*1000:.2f}ms"
