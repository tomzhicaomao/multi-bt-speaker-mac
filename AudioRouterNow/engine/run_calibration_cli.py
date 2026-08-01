#!/usr/bin/env python3
"""Standalone calibration CLI — runs with SYSTEM Python.
Outputs JSON to stdout, progress to stderr.
"""
import argparse, json, math, os, socket, statistics, sys, threading, time

def send_cmd(sock_path, token, payload, timeout=5.0, retries=3):
    payload = {**payload, "token": token}
    last_err = None
    for _ in range(retries):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(sock_path)
                s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode())
                buf = b""
                while b"\n" not in buf:
                    chunk = s.recv(65536)
                    if not chunk: break
                    buf += chunk
                return json.loads(buf.decode())
        except (ConnectionRefusedError, FileNotFoundError, OSError) as e:
            last_err = e
            time.sleep(1.0)
    raise last_err

def play_test_tone(sock_path, token, uid, freq_hz=1000, duration_ms=2000):
    return send_cmd(sock_path, token, {"cmd":"test_tone","uid":uid,"freq_hz":freq_hz,"duration_ms":duration_ms})

def generate_tone(duration_s, freq_hz, sample_rate, amplitude=0.3):
    n = int(sample_rate * duration_s)
    return [amplitude * math.sin(2*math.pi*freq_hz*i/sample_rate) for i in range(n)]

def bandpass_filter(samples, sr, low_hz=400, high_hz=9000):
    rc=1.0/(2*math.pi*low_hz); dt=1.0/sr; a=rc/(rc+dt)
    out=[0.0]*len(samples); out[0]=samples[0]
    for i in range(1,len(samples)):
        out[i]=a*(out[i-1]+samples[i]-samples[i-1])
    rc=1.0/(2*math.pi*high_hz); a=dt/(rc+dt)
    for i in range(1,len(out)):
        out[i]=out[i-1]+a*(out[i]-out[i-1])
    return out

def gcc_phat(sig, ref, sr, max_delay_s=1.0):
    import numpy as np
    sa=np.array(sig,dtype=np.float64); ra=np.array(ref,dtype=np.float64)
    n=len(sa)+len(ra)
    S=np.fft.rfft(sa,n=n); R=np.fft.rfft(ra,n=n)
    cc=np.fft.irfft(S*np.conj(R)/(np.abs(S*np.conj(R))+1e-10))
    ms=int(sr*max_delay_s)
    ccs=np.concatenate([cc[-ms:],cc[:ms+1]])
    mi=int(np.argmax(np.abs(ccs)))
    return float((mi-ms)/sr)

def compute_recommendations(medians_ms, max_delay_ms=500):
    """Equalize arrivals: the SLOWEST speaker keeps delay 0; every faster one
    is delayed by its head start over the slowest. (Delaying the slow device
    further would make the mismatch worse — the delay line can only delay.)"""
    if not medians_ms:
        return {}
    slowest_ms = max(medians_ms.values())
    return {uid: int(max(0, min(max_delay_ms, round(slowest_ms - med))))
            for uid, med in medians_ms.items()}


def measure_arrival(sock_path, token, uid, sample_rate,
                    tone_freq=1000, tone_dur_ms=3000):
    import sounddevice as sd

    silence_before_s=0.5; silence_after_s=0.5
    tone_dur_s=tone_dur_ms/1000.0
    total_dur=silence_before_s+tone_dur_s+silence_after_s
    total_samples=int(total_dur*sample_rate)

    silence_before=[0.0]*int(sample_rate*silence_before_s)
    silence_after=[0.0]*int(sample_rate*silence_after_s)
    tone_signal=generate_tone(tone_dur_s,tone_freq,sample_rate)
    ref_signal=silence_before+tone_signal+silence_after

    play_done=threading.Event()
    play_err=[None]
    def _play():
        try:
            play_test_tone(sock_path,token,uid,tone_freq,tone_dur_ms)
        except Exception as e:
            play_err[0]=e
            print(f"  Play error: {e}",file=sys.stderr,flush=True)
        finally:
            play_done.set()
    threading.Thread(target=_play,daemon=True).start()

    rec_done=threading.Event()
    rec_result=[None]
    def _record():
        try:
            r=sd.rec(total_samples,samplerate=sample_rate,channels=1,dtype="float32")
            sd.wait()
            rec_result[0]=r[:,0].tolist()
        except Exception as e:
            print(f"  Record error: {e}",file=sys.stderr,flush=True)
        finally:
            rec_done.set()
    threading.Thread(target=_record,daemon=True).start()

    play_done.wait(timeout=10)
    rec_done.wait(timeout=15)

    if rec_result[0] is None:
        return None

    rec=rec_result[0]
    rf=bandpass_filter(ref_signal,sample_rate)
    rfilt=bandpass_filter(rec,sample_rate)

    delay=gcc_phat(rfilt,rf,sample_rate,max_delay_s=1.0)
    if delay<-0.01 or delay>0.5:
        return None
    return delay

def run_calibration(sock_path,token,uids,
                    sample_rate=48000,num_measurements=3):
    all_arrivals={}

    print("Checking microphone...",file=sys.stderr,flush=True)
    try:
        import sounddevice as sd
        di=sd.query_devices(kind="input")
        print(f"Input: {di['name']}",file=sys.stderr,flush=True)
    except Exception as e:
        return {"success":False,"error":f"microphone unavailable: {e}"}

    for uid in uids:
        print(f"Measuring {uid}...",file=sys.stderr,flush=True)
        arrivals=[]
        for m in range(num_measurements):
            a=measure_arrival(sock_path,token,uid,sample_rate)
            if a is not None:
                arrivals.append(a)
                print(f"  {m+1}/{num_measurements}: {a*1000:.1f}ms",file=sys.stderr,flush=True)
            else:
                print(f"  {m+1}/{num_measurements}: no signal",file=sys.stderr,flush=True)
            time.sleep(1.5)
        all_arrivals[uid]=arrivals

    detected={uid:arr for uid,arr in all_arrivals.items() if arr}
    if len(detected)<2:
        return {"success":False,"error":f"只检测到 {len(detected)} 个音箱信号，至少需要 2 个"}

    medians={}
    for uid,arr in detected.items():
        medians[uid]=statistics.median(arr)

    slowest_uid=max(medians,key=medians.get)
    slowest_time=medians[slowest_uid]
    print(f"\nSlowest: {slowest_uid} at {slowest_time*1000:.1f}ms",file=sys.stderr,flush=True)

    recs=compute_recommendations({uid:med*1000 for uid,med in medians.items()})

    results={}
    for uid,arr in all_arrivals.items():
        if not arr:
            results[uid]={"measured_delay_ms":0,"relative_delay_ms":0,
                          "recommended_delay_ms":0,"confidence":0,"measurements_ms":[]}
            continue
        med=medians[uid]
        relative_ms=(med-slowest_time)*1000
        recommended=recs[uid]
        spread=(max(arr)-min(arr))*1000 if len(arr)>=2 else 0
        confidence=max(0,1.0-spread/10.0)
        results[uid]={"measured_delay_ms":med*1000,"relative_delay_ms":relative_ms,
                      "recommended_delay_ms":recommended,"confidence":confidence,
                      "measurements_ms":[x*1000 for x in arr]}

    return {"success":True,"slowest_uid":slowest_uid,
            "slowest_delay_ms":slowest_time*1000,"results":results}

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--socket",required=True)
    p.add_argument("--token",required=True)
    p.add_argument("--uids",required=True,nargs="+",help="All active speaker UIDs")
    p.add_argument("--sample-rate",type=int,default=48000)
    p.add_argument("--num-measurements",type=int,default=3)
    args=p.parse_args()
    try:
        r=run_calibration(args.socket,args.token,args.uids,
                          args.sample_rate,args.num_measurements)
    except Exception as e:
        r={"success":False,"error":str(e)}
    json.dump(r,sys.stdout,ensure_ascii=False)
    sys.stdout.write("\n"); sys.stdout.flush()
