/*
 * dsp.h — RT-safe pure DSP helpers for the AudioRouterNow Helper.
 *
 * Header-only (static inline): no malloc, no locks, no syscalls — usable
 * from the real-time IOProc AND from the unit-test harness
 * (tests/test_dsp.c), which compiles without CoreAudio.
 *
 * Single source of truth for the Multi-BT-Speaker DSP feature set:
 *   - per-device delay line with click-free crossfade on delay changes
 *   - channel routing (left / right / mono / stereo)
 *   - first-order IIR crossover filters (lowpass / highpass)
 *   - 5.1 → stereo downmix with soft clipping + per-channel extraction
 */

#ifndef ARN_DSP_H
#define ARN_DSP_H

#include <stdint.h>
#include <stdbool.h>
#include <string.h>

/* ── Delay line ────────────────────────────────────────────────────────── */
/*
 * Buffer sized so the full user range (MAX_DELAY_MS = 500 ms) works at the
 * documented best rate (48 kHz): 500 ms * 48 frames/ms = 24000 frames
 * * 2 channels = 48000 floats, rounded up to 49152.
 * At higher ring sample rates the delay is clamped (never silently aliased).
 */
#define ARN_DELAY_BUFFER_SAMPLES 65536u
#define ARN_DELAY_BUFFER_FRAMES  (ARN_DELAY_BUFFER_SAMPLES / 2u)
/*
 * The IOProc can deliver up to ARN_RING_CAPACITY/2 stereo frames per callback
 * (the helper clamps nFrames to ARN_RING_CAPACITY / ring_nch). A delay of D
 * frames must keep the read position at least one callback behind the write
 * region — otherwise the write-before-read overlap silently degrades the
 * delay (D == capacity/2 reads the just-written frame). Reserve that margin.
 */
#define ARN_DELAY_MAX_CALLBACK_FRAMES 8192u
#define ARN_DELAY_MAX_FRAMES     (ARN_DELAY_BUFFER_FRAMES - ARN_DELAY_MAX_CALLBACK_FRAMES)
#define ARN_CROSSFADE_MS         10u

/* Channel routing values */
#define ARN_CHANNEL_ROUTE_STEREO 0u
#define ARN_CHANNEL_ROUTE_LEFT   1u
#define ARN_CHANNEL_ROUTE_RIGHT  2u
#define ARN_CHANNEL_ROUTE_MONO   3u

/* Crossover filter values */
#define ARN_CROSSOVER_FULL       0u
#define ARN_CROSSOVER_LOWPASS    1u
#define ARN_CROSSOVER_HIGHPASS   2u
#define ARN_CROSSOVER_DEFAULT_HZ 200u

/* Soft-clip asymptote for the 5.1 downmix (1.25 → max |out| < 1.25) */
#define ARN_DSP_SOFT_CLIP_RANGE  0.25f

/*
 * Per-device delay line.
 *
 * Semantics: output frame f = input frame (f - comp_frames).
 * A delay change is applied click-free: the old path (snapshot buffer) is
 * blended into the new path over ARN_CROSSFADE_MS.
 */
typedef struct {
    float    *delay_buf;        /* ARN_DELAY_BUFFER_SAMPLES floats (stereo interleaved) */
    float    *old_delay_buf;    /* snapshot used by the old path during crossfade */
    uint32_t  write_pos;        /* next write slot (samples) */
    uint32_t  prev_comp_frames; /* delay in effect before the current change (frames) */
    uint32_t  old_comp_frames;  /* fixed old delay during the crossfade (frames) */
    uint32_t  old_read_base;    /* old-path read base (samples), advances with writes */
    uint32_t  delay_gen;        /* last applied generation */
    uint32_t  crossfade_total;  /* frames */
    uint32_t  crossfade_remaining;
} dsp_delay_line_t;

static inline void
dsp_delay_line_bind(dsp_delay_line_t *dl, float *delay_buf, float *old_delay_buf)
{
    memset(dl, 0, sizeof(*dl));
    dl->delay_buf     = delay_buf;
    dl->old_delay_buf = old_delay_buf;
}

/* Clamp a frame count to what the delay buffer can hold. */
static inline uint32_t
dsp_delay_clamp_frames(uint32_t delay_frames)
{
    return delay_frames > ARN_DELAY_MAX_FRAMES ? ARN_DELAY_MAX_FRAMES
                                               : delay_frames;
}

/* delay_ms → frames at the given ring sample rate, clamped to capacity. */
static inline uint32_t
dsp_delay_frames_for_ms(uint32_t delay_ms, uint32_t sample_rate)
{
    if (sample_rate == 0u) sample_rate = 48000u;
    uint64_t frames = ((uint64_t)delay_ms * (uint64_t)sample_rate) / 1000u;
    if (frames > ARN_DELAY_MAX_FRAMES) frames = ARN_DELAY_MAX_FRAMES;
    return (uint32_t)frames;
}

/*
 * In-place delay processing of an interleaved stereo buffer.
 *
 *   stereo     — 2*n_frames interleaved floats (in = out on return)
 *   comp_frames — requested delay in stereo frames (clamped internally)
 *   delay_gen   — generation counter bumped by the config thread on change
 *   sample_rate — ring sample rate, used for the crossfade duration
 */
static inline void
dsp_delay_process(dsp_delay_line_t *dl, float *stereo, uint32_t n_frames,
                  uint32_t comp_frames, uint32_t delay_gen, uint32_t sample_rate)
{
    const uint32_t CAP = ARN_DELAY_BUFFER_SAMPLES;
    uint32_t comp_s = dsp_delay_clamp_frames(comp_frames);
    uint32_t wp0    = dl->write_pos;
    bool     changed = (delay_gen != dl->delay_gen);

    if (changed) {
        dl->old_comp_frames = dsp_delay_clamp_frames(dl->prev_comp_frames);
        dl->old_read_base   = (wp0 + CAP - dl->old_comp_frames * 2u) % CAP;
        uint32_t sr = (sample_rate < 1000u) ? 48000u : sample_rate;
        dl->crossfade_total = (ARN_CROSSFADE_MS * sr) / 1000u;
        if (dl->crossfade_total < 1u) dl->crossfade_total = 1u;
        dl->crossfade_remaining = dl->crossfade_total;
        dl->delay_gen = delay_gen;
        /* NOTE: prev_comp_frames intentionally keeps the OLD value while the
         * crossfade runs — it is the "before" anchor. It is updated to the
         * new value only when the crossfade settles. */
    }

    /* Write phase. */
    uint32_t wp = wp0;
    for (uint32_t f = 0; f < n_frames; f++) {
        dl->delay_buf[wp]      = stereo[f * 2u];
        dl->delay_buf[wp + 1u] = stereo[f * 2u + 1u];
        wp = (wp + 2u) % CAP;
    }
    dl->write_pos = wp;

    /* Refresh the crossfade snapshot AFTER writing: the old path must be able
     * to read this callback's frames too (correct for small old delays). */
    if (dl->crossfade_remaining > 0u) {
        memcpy(dl->old_delay_buf, dl->delay_buf, CAP * sizeof(float));
    }

    /* Read phase. read_pos is anchored at wp0 (pre-write) so the effective
     * delay is exactly comp_s frames (output f = input f - comp_s). */
    if (comp_s > 0u) {
        uint32_t read_pos = (wp0 + CAP - comp_s * 2u) % CAP;
        for (uint32_t f = 0; f < n_frames; f++) {
            uint32_t rp  = (read_pos + f * 2u) % CAP;
            float    dl_l = dl->delay_buf[rp];
            float    dl_r = dl->delay_buf[rp + 1u];
            if (dl->crossfade_remaining > 0u) {
                float progress = 1.0f - (float)dl->crossfade_remaining
                                        / (float)dl->crossfade_total;
                float w_new = progress;
                float w_old = 1.0f - w_new;
                uint32_t old_rp = (dl->old_read_base + f * 2u) % CAP;
                dl_l = dl->old_delay_buf[old_rp]      * w_old + dl_l * w_new;
                dl_r = dl->old_delay_buf[old_rp + 1u] * w_old + dl_r * w_new;
                /* Per-frame decrement → a smooth ramp, not a per-callback step. */
                dl->crossfade_remaining--;
                if (dl->crossfade_remaining == 0u) {
                    dl->prev_comp_frames = comp_s;  /* settled: new "before" anchor */
                }
            }
            stereo[f * 2u]     = dl_l;
            stereo[f * 2u + 1u] = dl_r;
        }
        if (dl->crossfade_remaining > 0u) {
            dl->old_read_base = (dl->old_read_base + n_frames * 2u) % CAP;
        }
    } else {
        /* Delay 0 = pure pass-through; settle any pending crossfade. */
        dl->crossfade_remaining = 0u;
        dl->prev_comp_frames    = 0u;
    }
}

/* ── Channel routing ───────────────────────────────────────────────────── */

static inline void
dsp_apply_channel_route(float *stereo, uint32_t n_frames, uint32_t route)
{
    switch (route) {
        case ARN_CHANNEL_ROUTE_LEFT:   /* both channels output L */
            for (uint32_t f = 0; f < n_frames; f++) stereo[f * 2u + 1u] = stereo[f * 2u];
            break;
        case ARN_CHANNEL_ROUTE_RIGHT:  /* both channels output R */
            for (uint32_t f = 0; f < n_frames; f++) stereo[f * 2u] = stereo[f * 2u + 1u];
            break;
        case ARN_CHANNEL_ROUTE_MONO:   /* L+R mixed */
            for (uint32_t f = 0; f < n_frames; f++) {
                float m = (stereo[f * 2u] + stereo[f * 2u + 1u]) * 0.5f;
                stereo[f * 2u] = m;
                stereo[f * 2u + 1u] = m;
            }
            break;
        default:
            break; /* stereo: no change */
    }
}

/* ── Crossover filters ─────────────────────────────────────────────────── */

typedef struct {
    float prev_l;
    float prev_r;
} dsp_crossover_t;

static inline void
dsp_crossover_init(dsp_crossover_t *st)
{
    st->prev_l = 0.0f;
    st->prev_r = 0.0f;
}

/*
 * First-order IIR Butterworth filter (single pole), stateful across blocks.
 *   lowpass  → keeps < cutoff
 *   highpass → keeps ≥ cutoff (input minus lowpass branch)
 * alpha = dt / (dt + 1/(2π fc)) with dt = 1/sample_rate.
 */
static inline void
dsp_apply_crossover(dsp_crossover_t *st, float *stereo, uint32_t n_frames,
                    uint32_t type, uint32_t cutoff_hz, float sample_rate)
{
    if (type == ARN_CROSSOVER_FULL) return;
    if (cutoff_hz == 0u) cutoff_hz = ARN_CROSSOVER_DEFAULT_HZ;
    if (sample_rate <= 0.0f) sample_rate = 48000.0f;
    float alpha = (float)cutoff_hz
                  / ((float)cutoff_hz + sample_rate / (2.0f * 3.14159265f));
    for (uint32_t f = 0; f < n_frames; f++) {
        float l = stereo[f * 2u];
        float r = stereo[f * 2u + 1u];
        st->prev_l = st->prev_l + alpha * (l - st->prev_l);
        st->prev_r = st->prev_r + alpha * (r - st->prev_r);
        if (type == ARN_CROSSOVER_LOWPASS) {
            stereo[f * 2u]     = st->prev_l;
            stereo[f * 2u + 1u] = st->prev_r;
        } else { /* ARN_CROSSOVER_HIGHPASS */
            stereo[f * 2u]     = l - st->prev_l;
            stereo[f * 2u + 1u] = r - st->prev_r;
        }
    }
}

/* ── Ring-frame decode (5.1 downmix / channel extraction) ──────────────── */

/* Soft clipper: identity inside [-1,1], monotonic, asymptote at
 * 1 + ARN_DSP_SOFT_CLIP_RANGE (≈1.25). Replaces the old hard clip that
 * produced audible distortion (炸音) on loud 5.1 downmixes. */
static inline float
dsp_soft_clip(float x)
{
    if (x > 1.0f) {
        float u = x - 1.0f;
        return 1.0f + ARN_DSP_SOFT_CLIP_RANGE * (u / (1.0f + u));
    }
    if (x < -1.0f) {
        float u = -x - 1.0f;
        return -(1.0f + ARN_DSP_SOFT_CLIP_RANGE * (u / (1.0f + u)));
    }
    return x;
}

/*
 * Decode one interpolated stereo frame from an interleaved ring buffer.
 *
 *   samples  — ring sample array (interleaved, `nch` channels per frame)
 *   mask     — ring index mask (capacity - 1, power of two)
 *   idx0     — integer frame index (fractional part in `frac`)
 *   frac     — interpolation weight for frame idx0+1
 *   nch      — ring channels (2 = stereo, 6 = 5.1)
 *   mc_ch    — 0 = default mapping, 1..nch = extract that channel on both L/R
 */
static inline void
dsp_decode_frame(const float *samples, uint32_t mask,
                 uint32_t idx0, float frac,
                 uint32_t nch, uint32_t mc_ch,
                 float *out_l, float *out_r)
{
    float inv = 1.0f - frac;

    if (mc_ch > 0u && mc_ch <= nch) {
        /* Single-channel extraction: same channel on L and R. */
        uint32_t ch_idx = mc_ch - 1u;
        uint32_t si0    = ( idx0       * nch + ch_idx) & mask;
        uint32_t si2    = ((idx0 + 1u) * nch + ch_idx) & mask;
        float v = samples[si0] * inv + samples[si2] * frac;
        *out_l = v;
        *out_r = v;
        return;
    }

    if (nch == 6u) {
        /* 5.1 downmix: L = FL + 0.707C + 0.707SL, R = FR + 0.707C + 0.707SR,
         * then soft-clip instead of hard clip (no distortion at full scale). */
        float fl  = samples[( idx0       * 6u    ) & mask] * inv
                  + samples[((idx0 + 1u) * 6u    ) & mask] * frac;
        float fr  = samples[( idx0       * 6u + 1u) & mask] * inv
                  + samples[((idx0 + 1u) * 6u + 1u) & mask] * frac;
        float fc  = samples[( idx0       * 6u + 2u) & mask] * inv
                  + samples[((idx0 + 1u) * 6u + 2u) & mask] * frac;
        float fls = samples[( idx0       * 6u + 4u) & mask] * inv
                  + samples[((idx0 + 1u) * 6u + 4u) & mask] * frac;
        float frs = samples[( idx0       * 6u + 5u) & mask] * inv
                  + samples[((idx0 + 1u) * 6u + 5u) & mask] * frac;
        *out_l = dsp_soft_clip(fl + fc * 0.707f + fls * 0.707f);
        *out_r = dsp_soft_clip(fr + fc * 0.707f + frs * 0.707f);
        return;
    }

    /* Stereo passthrough (also handles nch == 1 defensively). */
    uint32_t spf = (nch > 1u) ? nch : 2u;
    uint32_t si0 = ( idx0       * spf    ) & mask;
    uint32_t si1 = ( idx0       * spf + 1u) & mask;
    uint32_t si2 = ((idx0 + 1u) * spf    ) & mask;
    uint32_t si3 = ((idx0 + 1u) * spf + 1u) & mask;
    *out_l = samples[si0] * inv + samples[si2] * frac;
    *out_r = samples[si1] * inv + samples[si3] * frac;
}

#endif /* ARN_DSP_H */
