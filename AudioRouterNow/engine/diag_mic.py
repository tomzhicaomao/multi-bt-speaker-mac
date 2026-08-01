import sys, os, time, math, threading, json, socket

sys.path.insert(0, os.path.expanduser("~/Projects/claude/projects/multi-bt-speaker/AudioRouterNow/engine"))
exec(open(os.path.expanduser("~/Projects/claude/projects/multi-bt-speaker/AudioRouterNow/engine/run_calibration_cli.py")).read().split("if __name__")[0])

TOKEN = open(os.path.expanduser("~/.audiorouter/helper.token")).read().strip()
SOCK = os.path.expanduser("~/.audiorouter/audiorouter.config.sock")
UID = "18-BC-5A-D8-9C-D2:output"
SR = 48000

import sounddevice as sd
import numpy as np

print("=== Test 1: Record 2 sec ambient noise ===", flush=True)
rec = sd.rec(2*SR, samplerate=SR, channels=1, dtype="float32")
sd.wait()
peak = float(np.max(np.abs(rec)))
rms = float(np.sqrt(np.mean(rec**2)))
print(f"  Peak: {peak:.4f}  RMS: {rms:.4f}  {'OK' if peak > 0.001 else 'TOO LOW'}", flush=True)

print("\n=== Test 2: Play 1kHz tone + record ===", flush=True)
total_dur = 0.3 + 2.0 + 0.5
total_samples = int(total_dur * SR)

play_done = threading.Event()
def _play():
    try:
        play_test_tone(SOCK, TOKEN, UID, 1000, 2000)
        print("  Play command sent OK", flush=True)
    except Exception as e:
        print(f"  Play error: {e}", flush=True)
    finally:
        play_done.set()

play_thread = threading.Thread(target=_play, daemon=True)
play_thread.start()
time.sleep(0.3)

rec = sd.rec(total_samples, samplerate=SR, channels=1, dtype="float32")
sd.wait()
play_done.wait(timeout=10)

peak = float(np.max(np.abs(rec)))
rms = float(np.sqrt(np.mean(rec**2)))
print(f"  Peak: {peak:.4f}  RMS: {rms:.4f}", flush=True)

tone_start = int(0.3 * SR)
tone_end = int(2.3 * SR)
tone_rms = float(np.sqrt(np.mean(rec[tone_start:tone_end]**2)))
print(f"  Tone region RMS: {tone_rms:.4f}  {'GOOD' if tone_rms > 0.005 else 'WEAK'}", flush=True)

print("\n=== Test 3: Cross-correlation ===", flush=True)
silence_before = [0.0] * int(0.3 * SR)
silence_after = [0.0] * int(0.5 * SR)
tone_signal = [0.3 * math.sin(2*math.pi*1000*i/SR) for i in range(int(2.0*SR))]
ref_signal = silence_before + tone_signal + silence_after

rec_list = rec[:, 0].tolist()
ref_filt = bandpass_filter(ref_signal, SR)
rec_filt = bandpass_filter(rec_list, SR)

delay = gcc_phat(rec_filt, ref_filt, SR, max_delay_s=0.5)
print(f"  Detected delay: {delay*1000:.1f}ms", flush=True)
print(f"  Result: {'OK' if 0 < delay < 0.5 else 'BAD (mic/speaker issue)'}", flush=True)
