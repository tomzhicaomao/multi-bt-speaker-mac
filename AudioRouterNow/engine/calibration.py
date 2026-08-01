"""
calibration.py — Automatic multi-speaker delay calibration.

Uses the Mac's built-in microphone to measure the arrival time of test tones
played through each speaker, then computes delay compensation values.

Dependencies (lazy-loaded, only during calibration):
  - numpy
  - sounddevice
"""

import logging
import os
import site
import statistics
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional


def _ensure_system_packages():
    """Add system Python's site-packages to sys.path so that packages installed
    via `pip3 install` (numpy, sounddevice) are importable inside a PyInstaller
    bundle which ships its own embedded Python."""
    if "sounddevice" in sys.modules:
        return  # already available
    # Typical macOS system Python paths
    candidates = [
        os.path.expanduser("~/Library/Python/3.11/lib/python/site-packages"),
        "/Library/Frameworks/Python.framework/Versions/3.11/lib/python3.11/site-packages",
        "/usr/local/lib/python3.11/site-packages",
        "/usr/local/lib/python3.12/site-packages",
        "/usr/local/lib/python3.13/site-packages",
    ]
    # Also try site.getsitepackages() if available
    try:
        candidates.extend(site.getsitepackages())
    except Exception:
        pass
    for p in candidates:
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class CalibrationResult:
    """Result for a single device."""
    uid: str
    name: str
    measured_delay_ms: float       # raw measured arrival time (ms)
    relative_delay_ms: float       # delay relative to reference (ms)
    recommended_delay_ms: int      # rounded value to apply (0-500)
    confidence: float              # 0.0-1.0, based on measurement consistency
    measurements_ms: List[float] = field(default_factory=list)


@dataclass
class CalibrationReport:
    """Full calibration report for all devices."""
    reference_uid: str
    reference_name: str
    results: Dict[str, CalibrationResult] = field(default_factory=dict)
    sample_rate: int = 48000
    success: bool = False
    error: Optional[str] = None


def compute_recommended_delays(medians_ms: Dict[str, float],
                               max_delay_ms: int = 500) -> Dict[str, int]:
    """Equalize arrival times across speakers.

    The helper's delay line can only DELAY a signal, never advance it.
    Therefore the slowest speaker must play with delay 0 and every faster
    speaker is delayed by its head start over the slowest one:

        recommended(d) = clamp(slowest_median - median(d), 0, max_delay_ms)

    (The old code recommended `median(d) - fastest_median` and applied it to
    the slow device — adding MORE delay to the already-late speaker, which
    made the mismatch strictly worse.)
    """
    if not medians_ms:
        return {}
    slowest_ms = max(medians_ms.values())
    return {
        uid: int(max(0, min(max_delay_ms, round(slowest_ms - med_ms))))
        for uid, med_ms in medians_ms.items()
    }


# ---------------------------------------------------------------------------
# Signal generation (pure Python, no numpy needed)
# ---------------------------------------------------------------------------

import math

def generate_chirp(duration_s: float = 2.0, sample_rate: int = 48000,
                   freq_start: float = 500.0, freq_end: float = 8000.0,
                   amplitude: float = 0.5) -> List[float]:
    """Generate a logarithmic chirp signal (list of floats, -1..1)."""
    n = int(sample_rate * duration_s)
    samples = []
    log_ratio = math.log(freq_end / freq_start)
    for i in range(n):
        t = i / sample_rate
        phase = 2 * math.pi * freq_start * duration_s / log_ratio * (
            math.exp(log_ratio * t / duration_s) - 1
        )
        # Fade in/out to avoid clicks (10ms each)
        env = 1.0
        fade_samples = int(sample_rate * 0.01)
        if i < fade_samples:
            env = i / fade_samples
        elif i > n - fade_samples:
            env = (n - i) / fade_samples
        samples.append(amplitude * env * math.sin(phase))
    return samples


def generate_silence(duration_s: float = 0.5, sample_rate: int = 48000) -> List[float]:
    """Generate silence."""
    return [0.0] * int(sample_rate * duration_s)


# ---------------------------------------------------------------------------
# Microphone recording
# ---------------------------------------------------------------------------

def record_from_mic(duration_s: float, sample_rate: int = 48000) -> List[float]:
    """Record from the default input device. Requires sounddevice."""
    _ensure_system_packages()
    import sounddevice as sd
    import numpy as np
    samples = sd.rec(int(duration_s * sample_rate), samplerate=sample_rate,
                     channels=1, dtype='float32')
    sd.wait()
    return samples[:, 0].tolist()


# ---------------------------------------------------------------------------
# Cross-correlation delay estimation
# ---------------------------------------------------------------------------

def _cross_correlate(sig: List[float], ref: List[float]) -> List[float]:
    """Simple time-domain cross-correlation. Returns correlation values."""
    import numpy as np
    sig_arr = np.array(sig, dtype=np.float64)
    ref_arr = np.array(ref, dtype=np.float64)
    # Use numpy FFT-based correlation for speed
    n = len(sig_arr) + len(ref_arr)
    SIG = np.fft.rfft(sig_arr, n=n)
    REF = np.fft.rfft(ref_arr, n=n)
    cc = np.fft.irfft(SIG * np.conj(REF), n=n)
    return cc.tolist()


def _gcc_phat(sig: List[float], ref: List[float], sample_rate: int,
              max_delay_s: float = 0.5) -> float:
    """GCC-PHAT delay estimation. Returns delay in seconds (positive = sig arrives later)."""
    import numpy as np
    sig_arr = np.array(sig, dtype=np.float64)
    ref_arr = np.array(ref, dtype=np.float64)
    n = len(sig_arr) + len(ref_arr)
    SIG = np.fft.rfft(sig_arr, n=n)
    REF = np.fft.rfft(ref_arr, n=n)
    R = SIG * np.conj(REF)
    R /= np.abs(R) + 1e-10  # phase transform
    cc = np.fft.irfft(R)
    # Search within max_delay
    max_shift = int(sample_rate * max_delay_s)
    # cc layout: [0, positive_lags, ..., negative_lags, ...]
    cc_search = np.concatenate([cc[-max_shift:], cc[:max_shift + 1]])
    max_idx = np.argmax(np.abs(cc_search))
    delay_s = (max_idx - max_shift) / sample_rate
    return float(delay_s)


# ---------------------------------------------------------------------------
# Bandpass filter (simple IIR, no scipy needed)
# ---------------------------------------------------------------------------

def _bandpass_filter(samples: List[float], sr: int,
                     low_hz: float = 400, high_hz: float = 9000) -> List[float]:
    """Simple 2nd-order Butterworth bandpass via cascaded highpass + lowpass."""
    import math
    # High-pass
    rc = 1.0 / (2 * math.pi * low_hz)
    dt = 1.0 / sr
    alpha = rc / (rc + dt)
    out = [0.0] * len(samples)
    out[0] = samples[0]
    for i in range(1, len(samples)):
        out[i] = alpha * (out[i - 1] + samples[i] - samples[i - 1])
    # Low-pass
    rc = 1.0 / (2 * math.pi * high_hz)
    alpha = dt / (rc + dt)
    for i in range(1, len(out)):
        out[i] = out[i - 1] + alpha * (out[i] - out[i - 1])
    return out


# ---------------------------------------------------------------------------
# Main calibration engine
# ---------------------------------------------------------------------------

class CalibrationEngine:
    """Orchestrates multi-speaker delay calibration.

    Usage:
        engine = CalibrationEngine(helper_client, device_manager)
        report = engine.run(reference_uid=None, num_measurements=3,
                            on_progress=print)
    """

    def __init__(self, helper_client, device_manager, sample_rate: int = 48000):
        self._helper = helper_client
        self._device_manager = device_manager
        self._sample_rate = sample_rate
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(
        self,
        reference_uid: Optional[str] = None,
        num_measurements: int = 3,
        on_progress: Optional[Callable[[str, int, int], None]] = None,
    ) -> CalibrationReport:
        """Run calibration. Returns CalibrationReport.

        Args:
            reference_uid: UID of the reference speaker (first active device if None).
            num_measurements: Number of measurements per device (median filtered).
            on_progress: callback(message, current_step, total_steps).
        """
        # Lazy import heavy deps (patch sys.path for PyInstaller bundles)
        _ensure_system_packages()
        try:
            import numpy  # noqa: F401
            import sounddevice  # noqa: F401
        except ImportError as e:
            return CalibrationReport(
                reference_uid="", reference_name="",
                error=f"缺少依赖: {e}. 请运行: pip3 install numpy sounddevice"
            )

        # Get active devices
        devices = self._device_manager.get_output_devices()
        active_names = set()  # populated from helper status
        status = self._helper.get_status() or {}
        active_uids = [d["uid"] for d in status.get("active", [])]

        if len(active_uids) < 2:
            return CalibrationReport(
                reference_uid="", reference_name="",
                error="需要至少 2 个活跃设备才能校准"
            )

        # Determine reference
        if reference_uid is None:
            reference_uid = active_uids[0]
        target_uids = [u for u in active_uids if u != reference_uid]

        ref_name = self._get_device_name(reference_uid, devices)
        total_steps = (1 + len(target_uids)) * num_measurements
        step = 0

        def progress(msg: str):
            nonlocal step
            step += 1
            if on_progress:
                on_progress(msg, step, total_steps)

        # Generate calibration signal
        chirp = generate_chirp(duration_s=2.0, sample_rate=self._sample_rate)
        silence_before = generate_silence(0.3, self._sample_rate)
        silence_after = generate_silence(0.5, self._sample_rate)

        report = CalibrationReport(
            reference_uid=reference_uid,
            reference_name=ref_name,
            sample_rate=self._sample_rate,
        )

        try:
            # Step 1: Measure reference speaker
            ref_arrivals = []
            for m in range(num_measurements):
                if self._cancelled:
                    return report
                progress(f"录制参考音箱 {ref_name} ({m+1}/{num_measurements})")
                arrival = self._measure_arrival(reference_uid, chirp,
                                                 silence_before, silence_after)
                if arrival is not None:
                    ref_arrivals.append(arrival)
                time.sleep(0.5)  # cooldown

            if not ref_arrivals:
                report.error = f"参考音箱 {ref_name} 未检测到信号"
                return report

            ref_median = statistics.median(ref_arrivals)

            # Step 2: Measure every speaker (reference + targets). All of them
            # need a recommendation — the slowest one gets 0 and the faster
            # ones get delayed, otherwise a stale delay on any device would
            # break the sync.
            medians: Dict[str, float] = {reference_uid: ref_median}
            arrivals: Dict[str, List[float]] = {reference_uid: ref_arrivals}
            names: Dict[str, str] = {reference_uid: ref_name}
            zero_uids: List[str] = []

            for target_uid in target_uids:
                target_name = self._get_device_name(target_uid, devices)
                target_arrivals = []

                for m in range(num_measurements):
                    if self._cancelled:
                        return report
                    progress(f"录制 {target_name} ({m+1}/{num_measurements})")
                    arrival = self._measure_arrival(target_uid, chirp,
                                                     silence_before, silence_after)
                    if arrival is not None:
                        target_arrivals.append(arrival)
                    time.sleep(0.5)

                if not target_arrivals:
                    zero_uids.append(target_uid)
                    report.results[target_uid] = CalibrationResult(
                        uid=target_uid, name=target_name,
                        measured_delay_ms=0, relative_delay_ms=0,
                        recommended_delay_ms=0, confidence=0,
                    )
                    continue

                medians[target_uid] = statistics.median(target_arrivals)
                arrivals[target_uid] = target_arrivals
                names[target_uid] = target_name

            # Step 3: recommendations — delay every faster speaker so all
            # arrive at the same time as the slowest one.
            recs = compute_recommended_delays(
                {uid: med * 1000 for uid, med in medians.items()}
            )

            for uid, med in medians.items():
                target_arrivals = arrivals[uid]
                relative_ms = (med - ref_median) * 1000
                # Confidence: lower spread = higher confidence
                if len(target_arrivals) >= 2:
                    spread = max(target_arrivals) - min(target_arrivals)
                    confidence = max(0, 1.0 - spread / 0.01)  # 10ms spread = 0 confidence
                else:
                    confidence = 0.5
                report.results[uid] = CalibrationResult(
                    uid=uid, name=names[uid],
                    measured_delay_ms=med * 1000,
                    relative_delay_ms=relative_ms,
                    recommended_delay_ms=recs[uid],
                    confidence=confidence,
                    measurements_ms=[a * 1000 for a in target_arrivals],
                )

            report.success = True

        except Exception as e:
            logger.exception("Calibration failed")
            report.error = str(e)

        return report

    def _measure_arrival(self, uid: str, chirp: List[float],
                         silence_before: List[float],
                         silence_after: List[float]) -> Optional[float]:
        """Play test tone through a device and record from mic. Returns arrival time in seconds."""
        import sounddevice as sd
        import numpy as np

        tone_freq = 1000   # Hz — must match the test_tone command
        tone_dur_ms = 2000 # ms

        # Build reference signal: silence + tone + silence (what the mic should capture)
        tone_samples = int(self._sample_rate * tone_dur_ms / 1000)
        tone_signal = [0.3 * math.sin(2 * math.pi * tone_freq * i / self._sample_rate)
                       for i in range(tone_samples)]
        total_samples = len(silence_before) + len(tone_signal) + len(silence_after)
        total_duration = total_samples / self._sample_rate

        # Start playback in background thread
        play_done = threading.Event()

        def _play():
            try:
                self._helper.test_tone(uid, freq_hz=tone_freq, duration_ms=tone_dur_ms)
            finally:
                play_done.set()

        play_thread = threading.Thread(target=_play, daemon=True)
        play_thread.start()

        # Record from mic
        recording = sd.rec(total_samples, samplerate=self._sample_rate,
                           channels=1, dtype='float32')
        sd.wait()
        play_done.wait(timeout=5)

        rec = recording[:, 0].tolist()

        # Build reference: silence + tone + silence
        ref_signal = silence_before + tone_signal + silence_after

        # Bandpass filter both signals
        rec_filtered = _bandpass_filter(rec, self._sample_rate, 400, 9000)
        ref_filtered = _bandpass_filter(ref_signal, self._sample_rate, 400, 9000)

        # GCC-PHAT to find arrival time
        delay = _gcc_phat(rec_filtered, ref_filtered, self._sample_rate,
                          max_delay_s=0.5)

        # The delay should be positive (recording arrives after playback)
        if delay < -0.01 or delay > 0.5:
            return None

        return delay

    def _get_device_name(self, uid: str, devices) -> str:
        for d in devices:
            if d.uid == uid:
                return d.name
        return uid
