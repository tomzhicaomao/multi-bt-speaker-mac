/*
 * test_dsp.c — unit tests for dsp.h (delay line, routing, crossover,
 * downmix/mc extraction) and shared_ring.h (SPSC ring buffer).
 *
 * Pure C11, no CoreAudio: compile with
 *     cc -O2 -Wall -Wextra -std=c11 -I.. tests/test_dsp.c -o test_dsp && ./test_dsp
 */

#include <stdio.h>
#include <string.h>
#include <math.h>

#include "../dsp.h"
#include "../shared_ring.h"

static int g_checks   = 0;
static int g_failures = 0;

#define CHECK(cond) do {                                                    \
    g_checks++;                                                             \
    if (!(cond)) {                                                          \
        g_failures++;                                                       \
        fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);     \
    }                                                                       \
} while (0)

#define CHECK_NEAR(a, b, eps) do {                                          \
    g_checks++;                                                             \
    float _a = (a), _b = (b);                                               \
    if (fabsf(_a - _b) > (eps)) {                                           \
        g_failures++;                                                       \
        fprintf(stderr, "FAIL %s:%d: |%g - %g| > %g\n",                     \
                __FILE__, __LINE__, (double)_a, (double)_b, (double)(eps)); \
    }                                                                       \
} while (0)

/* ── shared_ring.h tests ──────────────────────────────────────────────── */

static ARNSharedRing g_ring;

static void test_ring_init(void)
{
    arn_ring_init(&g_ring);
    CHECK(g_ring.magic == ARN_RING_MAGIC);
    CHECK(g_ring.version == ARN_RING_VERSION);
    CHECK(g_ring.capacity == ARN_RING_CAPACITY);
    CHECK(g_ring.channels == 6u);
    CHECK(atomic_load_explicit(&g_ring.write_idx, memory_order_relaxed) == 0u);
    CHECK(atomic_load_explicit(&g_ring.read_idx,  memory_order_relaxed) == 0u);
    CHECK(atomic_load_explicit(&g_ring.sample_rate, memory_order_relaxed) == 48000u);
}

static void test_ring_write_read_roundtrip(void)
{
    arn_ring_init(&g_ring);
    float in[12];
    float out[12];
    for (int i = 0; i < 12; i++) in[i] = (float)(i + 1);
    CHECK(arn_ring_write(&g_ring, in, 12) == 12u);
    CHECK(arn_ring_read(&g_ring, out, 12) == 12u);
    for (int i = 0; i < 12; i++) CHECK(out[i] == in[i]);
    /* Ring is empty again */
    CHECK(arn_ring_frames_available(&g_ring) == 0u);
}

static void test_ring_wraparound(void)
{
    arn_ring_init(&g_ring);
    /* Write in chunks until we pass the capacity boundary */
    float buf[256];
    for (int i = 0; i < 256; i++) buf[i] = (float)i;
    uint32_t written = 0;
    for (int i = 0; i < (int)(ARN_RING_CAPACITY / 256) + 2; i++) {
        written += arn_ring_write(&g_ring, buf, 256);
    }
    CHECK(written == ARN_RING_CAPACITY); /* full */
    /* read back the first chunk: oldest data at read_idx */
    float out[256];
    CHECK(arn_ring_read(&g_ring, out, 256) == 256u);
    CHECK(out[0] == 0.0f);
    CHECK(out[255] == 255.0f);
    /* now the ring is no longer full → writes succeed again */
    CHECK(arn_ring_write(&g_ring, buf, 256) == 256u);
}

static void test_ring_overflow_returns_zero(void)
{
    arn_ring_init(&g_ring);
    float buf[64];
    memset(buf, 0, sizeof(buf));
    /* Fill the ring completely */
    uint32_t written = 0;
    while (written < ARN_RING_CAPACITY) {
        uint32_t w = arn_ring_write(&g_ring, buf, 64);
        written += w;
    }
    /* Full → write must return 0 (drop frame, never block) */
    CHECK(arn_ring_write(&g_ring, buf, 64) == 0u);
    /* Read one chunk → write succeeds again */
    CHECK(arn_ring_read(&g_ring, buf, 64) == 64u);
    CHECK(arn_ring_write(&g_ring, buf, 64) == 64u);
}

static void test_ring_write_guard_protects_unread_data(void)
{
    /* Regression (2026-08-01): when the consumer lags more than one ring
     * length behind, `capacity - (w-r)` underflows and the producer used to
     * overwrite the unread samples → audible garbage/stutter on BT speakers.
     * The guard must drop writes instead. */
    arn_ring_init(&g_ring);
    float in[64];
    for (int i = 0; i < 64; i++) in[i] = 123.0f + (float)i;
    CHECK(arn_ring_write(&g_ring, in, 64) == 64u);
    float out[8];
    CHECK(arn_ring_read(&g_ring, out, 8) == 8u);   /* 56 samples unread */
    uint32_t w = 1u;
    for (int i = 0; i < (int)(ARN_RING_CAPACITY / 64) + 8; i++) {
        w = arn_ring_write(&g_ring, in, 64);
        if (w == 0u) break;
    }
    CHECK(w == 0u);   /* guard tripped: producer must NOT overwrite */
    /* oldest unread sample is still intact */
    uint32_t ridx = atomic_load_explicit(&g_ring.read_idx, memory_order_relaxed);
    CHECK(g_ring.samples[ridx & ARN_RING_MASK] == 123.0f + 8.0f);
    /* the remaining unread history can still be read back exactly */
    float old[56];
    CHECK(arn_ring_read(&g_ring, old, 56) == 56u);
    CHECK(old[0] == 123.0f + 8.0f);
    CHECK(old[55] == 123.0f + 63.0f);
}

static void test_ring_underrun_outputs_silence(void)
{
    arn_ring_init(&g_ring);
    float in[4]  = {1.0f, -1.0f, 0.5f, -0.5f};
    float out[16];
    memset(out, 0x7F, sizeof(out)); /* poison */
    arn_ring_write(&g_ring, in, 4);
    /* reading 16 when only 4 are available → silence + 0 */
    CHECK(arn_ring_read(&g_ring, out, 16) == 0u);
    for (int i = 0; i < 16; i++) CHECK(out[i] == 0.0f);
}

static void test_ring_set_sample_rate_flushes(void)
{
    arn_ring_init(&g_ring);
    float in[12];
    memset(in, 0, sizeof(in));
    arn_ring_write(&g_ring, in, 12);
    CHECK(arn_ring_frames_available(&g_ring) > 0u);

    uint32_t gen_before = atomic_load_explicit(&g_ring.sr_change_gen, memory_order_relaxed);
    arn_ring_set_sample_rate(&g_ring, 96000u);
    CHECK(atomic_load_explicit(&g_ring.sample_rate, memory_order_relaxed) == 96000u);
    CHECK(atomic_load_explicit(&g_ring.write_idx, memory_order_relaxed) == 0u);
    CHECK(atomic_load_explicit(&g_ring.read_idx,  memory_order_relaxed) == 0u);
    CHECK(arn_ring_frames_available(&g_ring) == 0u);
    uint32_t gen_after = atomic_load_explicit(&g_ring.sr_change_gen, memory_order_relaxed);
    CHECK(gen_after == gen_before + 1u);

    /* Setting the same rate is a no-op */
    uint32_t gen2 = atomic_load_explicit(&g_ring.sr_change_gen, memory_order_relaxed);
    arn_ring_set_sample_rate(&g_ring, 96000u);
    CHECK(atomic_load_explicit(&g_ring.sr_change_gen, memory_order_relaxed) == gen2);
}

/* ── dsp.h delay line tests ───────────────────────────────────────────── */

static float g_delay_buf[ARN_DELAY_BUFFER_SAMPLES];
static float g_old_buf[ARN_DELAY_BUFFER_SAMPLES];
static dsp_delay_line_t g_dl;

static void reset_delay_buffers(void)
{
    memset(g_delay_buf, 0, sizeof(g_delay_buf));
    memset(g_old_buf, 0, sizeof(g_old_buf));
    dsp_delay_line_bind(&g_dl, g_delay_buf, g_old_buf);
}

static void test_delay_zero_is_passthrough(void)
{
    reset_delay_buffers();
    float ref[8] = {0.1f, -0.2f, 0.3f, -0.4f, 0.5f, -0.6f, 0.7f, -0.8f};
    float buf[8];
    memcpy(buf, ref, sizeof(buf));
    dsp_delay_process(&g_dl, buf, 4, 0u, 0u, 48000u);
    for (int i = 0; i < 8; i++) CHECK(buf[i] == ref[i]);
}

static void test_delay_exact_after_settle(void)
{
    const uint32_t SR      = 48000u;
    const uint32_t NF      = 240u;   /* frames per callback */
    const uint32_t D       = 100u;   /* delay in frames */
    const uint32_t CALLBACKS = 8u;   /* 1 crossfade (480 frames) + settle */
    reset_delay_buffers();

    /* Feed a monotonic ramp: callback k, frame f → value k*NF+f.
     * Once settled, output(k,f) must equal input(k,f) - D. */
    float buf[NF * 2];
    for (uint32_t k = 0; k < CALLBACKS; k++) {
        for (uint32_t f = 0; f < NF; f++) { buf[f*2] = (float)(k*NF + f); buf[f*2+1] = (float)(k*NF + f); }
        /* gen=1 on the first callback arms the crossfade (0 → D) */
        uint32_t gen = (k == 0) ? 1u : 1u;
        dsp_delay_process(&g_dl, buf, NF, D, gen, SR);
        for (uint32_t f = 0; f < NF; f++) {
            float expect = (float)(k*NF + f);
            if (k >= 3) expect -= (float)D;   /* settled after 2 crossfade callbacks */
            else if (k == 0) {
                /* first callback: pure old path (progress starts at 0) = undelayed */
                expect = (float)(k*NF + f);
            }
            /* During the fade callbacks just verify bounded/no-NaN; exactness after k>=3 */
            if (k >= 3) {
                CHECK_NEAR(buf[f*2], expect, 1e-3f);
                CHECK_NEAR(buf[f*2+1], expect, 1e-3f);
            } else {
                CHECK(isfinite(buf[f*2]));
                CHECK(fabsf(buf[f*2]) < 1e6f);
            }
        }
    }
}

static void test_delay_crossfade_blends_old_to_new(void)
{
    const uint32_t SR = 48000u;
    const uint32_t NF = 240u;
    const uint32_t D  = 100u;
    reset_delay_buffers();

    /* Warm-up with delay 0, gen 0 (fills the buffer with a ramp) */
    float buf[NF * 2];
    const uint32_t WARM = 3u;
    for (uint32_t k = 0; k < WARM; k++) {
        for (uint32_t f = 0; f < NF; f++) { buf[f*2] = (float)(k*NF + f); buf[f*2+1] = (float)(k*NF + f); }
        dsp_delay_process(&g_dl, buf, NF, 0u, 0u, SR);
    }

    /* Change: delay 0 → 100 frames. First callback k=WARM.
     * Correct crossfade: frame 0 = old path (undelayed value 720) ramping toward
     * the new path (value 620..). The old buggy code (old_rp==rp) outputs the
     * new path immediately (620 at frame 0). */
    uint32_t base = WARM * NF; /* 720 */
    for (uint32_t f = 0; f < NF; f++) { buf[f*2] = (float)(base + f); buf[f*2+1] = (float)(base + f); }
    dsp_delay_process(&g_dl, buf, NF, D, 1u, SR);

    /* Frame 0 must be the OLD path (undelayed), NOT the new (delayed) value. */
    CHECK_NEAR(buf[0], (float)base, 0.5f);
    /* Half-way through the fade the output is a blend, biased toward old. */
    CHECK_NEAR(buf[(NF-1)*2], (float)(base + (NF-1)) - (float)D * ((float)(NF-1)/480.0f), 2.0f);
    /* No discontinuity vs the previous callback's last sample (ramp slope 1). */
    CHECK(fabsf(buf[0] - (float)(base - 1)) < 1.5f);

    /* Second callback: fade continues (progress ~0.5 at frame 0). */
    for (uint32_t f = 0; f < NF; f++) { buf[f*2] = (float)(base + NF + f); buf[f*2+1] = (float)(base + NF + f); }
    dsp_delay_process(&g_dl, buf, NF, D, 1u, SR);
    CHECK_NEAR(buf[0], (float)(base + NF) - (float)D * 0.5f, 2.0f);

    /* Third callback: fully settled → exact new delay. */
    for (uint32_t f = 0; f < NF; f++) { buf[f*2] = (float)(base + 2*NF + f); buf[f*2+1] = (float)(base + 2*NF + f); }
    dsp_delay_process(&g_dl, buf, NF, D, 1u, SR);
    for (uint32_t f = 0; f < NF; f++) {
        CHECK_NEAR(buf[f*2], (float)(base + 2*NF + f - D), 1e-3f);
    }
}

static void test_delay_dc_stays_stable_through_changes(void)
{
    const uint32_t SR = 48000u;
    const uint32_t NF = 512u;
    reset_delay_buffers();

    float buf[NF * 2];
    for (int i = 0; i < (int)(NF*2); i++) buf[i] = 0.5f;

    /* Prime: fill the entire delay buffer with DC before any delay change,
     * so delayed reads never hit unwritten history. */
    for (int p = 0; p < 100; p++) dsp_delay_process(&g_dl, buf, NF, 0u, 0u, SR);

    uint32_t gen = 0u;
    const uint32_t delays[] = {0u, 200u, 0u, 4800u, 100u};
    for (size_t d = 0; d < sizeof(delays)/sizeof(delays[0]); d++) {
        gen++;
        dsp_delay_process(&g_dl, buf, NF, delays[d], gen, SR);
        for (uint32_t f = 0; f < NF; f++) {
            CHECK_NEAR(buf[f*2], 0.5f, 1e-6f);
            CHECK_NEAR(buf[f*2+1], 0.5f, 1e-6f);
        }
    }
}

static void test_delay_clamp_prevents_alias(void)
{
    const uint32_t SR = 48000u;
    const uint32_t NF = 256u;
    const float OFFSET = 100000.0f;   /* keep expected values positive */
    reset_delay_buffers();

    /* helper: 500ms @48k = 24000 frames fits; 500ms @96k = 48000 → clamped */
    CHECK(dsp_delay_frames_for_ms(500u, 48000u) == 24000u);
    CHECK(dsp_delay_frames_for_ms(500u, 96000u) == ARN_DELAY_MAX_FRAMES);
    CHECK(dsp_delay_clamp_frames(ARN_DELAY_BUFFER_FRAMES + 5000u) == ARN_DELAY_MAX_FRAMES);
    CHECK(dsp_delay_clamp_frames(ARN_DELAY_MAX_FRAMES) == ARN_DELAY_MAX_FRAMES);

    /* Behavioral: a request beyond capacity must not alias/wrap. Prime enough
     * history (>= ARN_DELAY_BUFFER_FRAMES frames) so the clamped delay reads
     * valid samples, then verify the delay equals the clamped max exactly. */
    float buf[NF * 2];
    for (uint32_t k = 0; k < 100u; k++) {   /* 25600 frames > 24576 */
        for (uint32_t f = 0; f < NF; f++) { buf[f*2] = OFFSET + (float)(k*NF + f); buf[f*2+1] = OFFSET + (float)(k*NF + f); }
        dsp_delay_process(&g_dl, buf, NF, 0u, 0u, SR);
    }
    /* apply the (clamped) delay and let the crossfade settle */
    for (uint32_t k = 0; k < 4u; k++) {
        for (uint32_t f = 0; f < NF; f++) { buf[f*2] = OFFSET + (float)((100u + k)*NF + f); buf[f*2+1] = OFFSET + (float)((100u + k)*NF + f); }
        dsp_delay_process(&g_dl, buf, NF, ARN_DELAY_MAX_FRAMES + 1000u, 1u, SR);
    }
    /* settled: output = input delayed by exactly the clamped max */
    for (uint32_t f = 0; f < NF; f++) {
        float expect = OFFSET + (float)(103u*NF + f) - (float)ARN_DELAY_MAX_FRAMES;
        CHECK_NEAR(buf[f*2], expect, 1e-3f);
        CHECK_NEAR(buf[f*2+1], expect, 1e-3f);
    }
}

/* ── dsp.h channel routing tests ──────────────────────────────────────── */

static void test_channel_route(void)
{
    float buf[8] = {0.1f, 0.2f, 0.3f, 0.4f, 0.5f, 0.6f, 0.7f, 0.8f};

    dsp_apply_channel_route(buf, 4, ARN_CHANNEL_ROUTE_STEREO);
    CHECK_NEAR(buf[0], 0.1f, 1e-6f); CHECK_NEAR(buf[1], 0.2f, 1e-6f);

    dsp_apply_channel_route(buf, 4, ARN_CHANNEL_ROUTE_LEFT);
    CHECK_NEAR(buf[1], 0.1f, 1e-6f); CHECK_NEAR(buf[3], 0.3f, 1e-6f);

    float buf2[8] = {0.1f, 0.2f, 0.3f, 0.4f, 0.5f, 0.6f, 0.7f, 0.8f};
    dsp_apply_channel_route(buf2, 4, ARN_CHANNEL_ROUTE_RIGHT);
    CHECK_NEAR(buf2[0], 0.2f, 1e-6f); CHECK_NEAR(buf2[2], 0.4f, 1e-6f);

    float buf3[8] = {0.1f, 0.2f, 0.3f, 0.4f, 0.5f, 0.6f, 0.7f, 0.8f};
    dsp_apply_channel_route(buf3, 4, ARN_CHANNEL_ROUTE_MONO);
    CHECK_NEAR(buf3[0], 0.15f, 1e-6f); CHECK_NEAR(buf3[1], 0.15f, 1e-6f);
    CHECK_NEAR(buf3[4], 0.55f, 1e-6f); CHECK_NEAR(buf3[5], 0.55f, 1e-6f);
}

/* ── dsp.h crossover tests ────────────────────────────────────────────── */

static void test_crossover_dc_and_highfreq(void)
{
    const uint32_t NF = 512u;
    const float SR = 48000.0f;
    const float F_CUT = 200.0f;
    float buf[NF * 2];
    dsp_crossover_t st;
    dsp_crossover_init(&st);

    /* DC (0 Hz) must pass the lowpass with unity gain and vanish in the highpass */
    for (int i = 0; i < (int)(NF*2); i++) buf[i] = 0.7f;
    dsp_apply_crossover(&st, buf, NF, ARN_CROSSOVER_LOWPASS, (uint32_t)F_CUT, SR);
    CHECK_NEAR(buf[(NF-1)*2], 0.7f, 1e-3f);
    CHECK_NEAR(buf[(NF-1)*2+1], 0.7f, 1e-3f);

    dsp_crossover_init(&st);
    for (int i = 0; i < (int)(NF*2); i++) buf[i] = 0.7f;
    dsp_apply_crossover(&st, buf, NF, ARN_CROSSOVER_HIGHPASS, (uint32_t)F_CUT, SR);
    CHECK_NEAR(buf[(NF-1)*2], 0.0f, 1e-3f);
    CHECK_NEAR(buf[(NF-1)*2+1], 0.0f, 1e-3f);

    /* A high-frequency tone (5 kHz ≫ 200 Hz) must be strongly attenuated by
     * the lowpass (single-pole: > 20× per decade ≈ < -27 dB). */
    dsp_crossover_init(&st);
    for (uint32_t f = 0; f < NF; f++) {
        float v = sinf(2.0f * 3.14159265f * 5000.0f * (float)f / SR);
        buf[f*2] = v; buf[f*2+1] = v;
    }
    dsp_apply_crossover(&st, buf, NF, ARN_CROSSOVER_LOWPASS, (uint32_t)F_CUT, SR);
    float rms = 0.0f;
    for (uint32_t f = NF/2; f < NF; f++) rms += buf[f*2] * buf[f*2];
    rms = sqrtf(rms / (NF/2));
    CHECK(rms < 0.15f); /* input RMS ≈ 0.707 → output must be much lower */
}

static void test_crossover_state_continuous_across_blocks(void)
{
    const uint32_t NF = 128u;
    const float SR = 48000.0f;
    /* Split a DC step into two blocks and compare with one block */
    float a[NF*2], b[NF*2], c[NF*4];
    for (int i = 0; i < (int)(NF*4); i++) c[i] = 0.9f;

    dsp_crossover_t st;
    dsp_crossover_init(&st);
    dsp_apply_crossover(&st, c, NF*2, ARN_CROSSOVER_LOWPASS, 200u, SR);

    dsp_crossover_t st2;
    dsp_crossover_init(&st2);
    for (int i = 0; i < (int)(NF*2); i++) { a[i] = 0.9f; b[i] = 0.9f; }
    dsp_apply_crossover(&st2, a, NF, ARN_CROSSOVER_LOWPASS, 200u, SR);
    dsp_apply_crossover(&st2, b, NF, ARN_CROSSOVER_LOWPASS, 200u, SR);

    for (int i = 0; i < (int)(NF*2); i++) {
        CHECK_NEAR(a[i], c[i], 1e-5f);
        CHECK_NEAR(b[i], c[NF*2 + i], 1e-5f);
    }
}

/* ── dsp.h downmix / mc extraction / soft clip tests ──────────────────── */

static float g_ring6[ARN_RING_CAPACITY]; /* 6ch interleaved ring sample area */

static void test_decode_stereo_passthrough(void)
{
    memset(g_ring6, 0, sizeof(g_ring6));
    /* stereo layout: frames of 2 */
    g_ring6[0] = 1.0f; g_ring6[1] = -1.0f;
    g_ring6[2] = 2.0f; g_ring6[3] = -2.0f;
    float l, r;
    dsp_decode_frame(g_ring6, ARN_RING_MASK, 0, 0.0f, 2u, 0u, &l, &r);
    CHECK_NEAR(l, 1.0f, 1e-6f); CHECK_NEAR(r, -1.0f, 1e-6f);
    dsp_decode_frame(g_ring6, ARN_RING_MASK, 1, 0.0f, 2u, 0u, &l, &r);
    CHECK_NEAR(l, 2.0f, 1e-6f); CHECK_NEAR(r, -2.0f, 1e-6f);
}

static void test_decode_51_downmix_coefficients(void)
{
    memset(g_ring6, 0, sizeof(g_ring6));
    /* frame 0: FL=1, FR=0.5, C=0.2, LFE=9, SL=0.1, SR=0.3 */
    g_ring6[0] = 1.0f;  g_ring6[1] = 0.5f;
    g_ring6[2] = 0.2f;  g_ring6[3] = 9.0f;
    g_ring6[4] = 0.1f;  g_ring6[5] = 0.3f;
    float l, r;
    dsp_decode_frame(g_ring6, ARN_RING_MASK, 0, 0.0f, 6u, 0u, &l, &r);
    /* The downmix sum exceeds 1.0 → the soft clipper is active (no hard clip). */
    CHECK_NEAR(l, dsp_soft_clip(1.0f + 0.2f*0.707f + 0.1f*0.707f), 1e-5f);
    CHECK_NEAR(r, 0.5f + 0.2f*0.707f + 0.3f*0.707f, 1e-5f);
}

static void test_decode_51_downmix_soft_clip_no_hard_distortion(void)
{
    memset(g_ring6, 0, sizeof(g_ring6));
    /* All channels at full scale: old code hard-clipped to 1.0 with a
     * discontinuity; the soft clipper keeps the signal bounded and monotonic. */
    for (int i = 0; i < 6; i++) g_ring6[i] = 1.0f;
    float l, r;
    dsp_decode_frame(g_ring6, ARN_RING_MASK, 0, 0.0f, 6u, 0u, &l, &r);
    CHECK(l > 1.0f && l < 1.25f);   /* above 1 but smoothly limited */
    CHECK(r > 1.0f && r < 1.25f);
    /* soft clip helper: identity inside [-1,1], monotonic, bounded, no NaN */
    CHECK_NEAR(dsp_soft_clip(0.0f), 0.0f, 1e-7f);
    CHECK_NEAR(dsp_soft_clip(0.5f), 0.5f, 1e-7f);
    CHECK_NEAR(dsp_soft_clip(1.0f), 1.0f, 1e-7f);
    CHECK_NEAR(dsp_soft_clip(-1.0f), -1.0f, 1e-7f);
    float prev = -2.0f;
    for (float x = -4.0f; x <= 4.0f; x += 0.05f) {
        float y = dsp_soft_clip(x);
        CHECK(isfinite(y));
        CHECK(fabsf(y) < 1.25f);
        CHECK(y >= prev - 1e-6f); /* monotonic */
        prev = y;
    }
}

static void test_decode_mc_extraction(void)
{
    memset(g_ring6, 0, sizeof(g_ring6));
    /* frame 0: FL=1 FR=2 C=3 LFE=4 SL=5 SR=6; frame 1: +10 each */
    for (int i = 0; i < 6; i++)     g_ring6[i] = (float)(i + 1);
    for (int i = 0; i < 6; i++)     g_ring6[6 + i] = (float)(i + 11);
    float l, r;
    /* extract FR (channel 2) → both L and R equal FR */
    dsp_decode_frame(g_ring6, ARN_RING_MASK, 0, 0.0f, 6u, 2u, &l, &r);
    CHECK_NEAR(l, 2.0f, 1e-6f); CHECK_NEAR(r, 2.0f, 1e-6f);
    /* extract SL (channel 5) */
    dsp_decode_frame(g_ring6, ARN_RING_MASK, 0, 0.0f, 6u, 5u, &l, &r);
    CHECK_NEAR(l, 5.0f, 1e-6f); CHECK_NEAR(r, 5.0f, 1e-6f);
    /* interpolation between frame 0 and frame 1 */
    dsp_decode_frame(g_ring6, ARN_RING_MASK, 0, 0.5f, 6u, 3u, &l, &r);
    CHECK_NEAR(l, 8.0f, 1e-5f);  /* (3 + 13)/2 */
    CHECK_NEAR(r, 8.0f, 1e-5f);
    /* out-of-range mc_ch (> nch) falls back to the default mapping */
    dsp_decode_frame(g_ring6, ARN_RING_MASK, 0, 0.0f, 6u, 9u, &l, &r);
    CHECK_NEAR(l, dsp_soft_clip(1.0f + 3.0f*0.707f + 5.0f*0.707f), 1e-4f);
}

int main(void)
{
    test_ring_init();
    test_ring_write_read_roundtrip();
    test_ring_wraparound();
    test_ring_overflow_returns_zero();
    test_ring_write_guard_protects_unread_data();
    test_ring_underrun_outputs_silence();
    test_ring_set_sample_rate_flushes();

    test_delay_zero_is_passthrough();
    test_delay_exact_after_settle();
    test_delay_crossfade_blends_old_to_new();
    test_delay_dc_stays_stable_through_changes();
    test_delay_clamp_prevents_alias();

    test_channel_route();
    test_crossover_dc_and_highfreq();
    test_crossover_state_continuous_across_blocks();

    test_decode_stereo_passthrough();
    test_decode_51_downmix_coefficients();
    test_decode_51_downmix_soft_clip_no_hard_distortion();
    test_decode_mc_extraction();

    printf("%d checks, %d failures\n", g_checks, g_failures);
    return g_failures == 0 ? 0 : 1;
}
