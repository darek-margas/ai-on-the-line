/* SPDX-License-Identifier: AGPL-3.0-or-later
 * Copyright (C) 2026 Darek Margas. See NOTICE.
 *
 * aotl-level: level the sides of a recorded phone call and mix them.
 *
 *   aotl-level -o out.wav [-t dBFS] [--skip from-to ...] side1.wav side2.wav ...
 *
 * Each input is one side of the call, recorded on its own (MixMonitor's r()
 * and t() files): 16-bit mono PCM, all at the same sample rate.
 *
 * For each side: a 120 Hz highpass, then the loudness of its speech is
 * measured (quiet stretches, clicks and, with --skip, hold music are left out), and
 * one gain for the whole side brings that speech to the target. A limiter
 * catches the peaks. The sides are added and limited once more.
 *
 * Everything is streamed: memory use doesn't grow with the length of the call.
 * The output is written under a temporary name and renamed at the end, so a
 * failure never leaves a half-written recording. Exit status 0 on success,
 * 1 on a failure while working, 2 on bad arguments.
 *
 * Build: cc -std=c11 -O2 -Wall -Wextra -o aotl-level aotl-level.c -lm
 */
#define _POSIX_C_SOURCE 200809L
#define _FILE_OFFSET_BITS 64

#include <errno.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

#define VERSION "1"

#define MAX_INPUTS 8
#define MAX_SKIPS 256
#define CHUNK 4096 /* frames per read */

#define HIGHPASS_HZ 120.0
#define BLOCK_SECONDS 0.4       /* loudness is measured over blocks this long */
#define ABSOLUTE_GATE_DB (-50.0) /* blocks below this are silence or line noise */
#define RELATIVE_GATE_DB (-10.0) /* and blocks this far below the rest are pauses */
#define BURST_DB 10.0            /* blocks this far above the usual one are a click or a bang */
#define DEFAULT_TARGET_DB (-20.0)
#define MAX_GAIN_DB 30.0 /* a side with almost nothing on it is not turned into hiss */
#define MIN_GAIN_DB (-20.0)
#define CEILING 0.891 /* -1 dBFS */
#define LOOKAHEAD_SECONDS 0.005
#define RELEASE_SECONDS 0.08

static const char *prog = "aotl-level";

static void fail(const char *name, const char *what)
{
    fprintf(stderr, "%s: %s: %s\n", prog, name, what);
}

/* ---- WAV input ---- */

struct wav {
    FILE *f;
    const char *name;
    uint32_t rate;
    off_t data_start;
    uint64_t frames; /* in the file */
    uint64_t left;   /* not yet read in this pass */
};

static uint32_t le32(const unsigned char *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static uint16_t le16(const unsigned char *p)
{
    return (uint16_t)(p[0] | p[1] << 8);
}

/* Opens a WAV file and finds its samples. Refuses anything but 16-bit mono
 * PCM. Sizes in the file are not trusted: every one is checked against the
 * length of the file, and a data chunk that claims more than is there (a
 * recording that was never closed properly has 0) is cut to what is there. */
static int wav_open(struct wav *w, const char *name)
{
    unsigned char h[40];
    off_t size, pos;
    int have_fmt = 0;

    memset(w, 0, sizeof *w);
    w->name = name;
    w->f = fopen(name, "rb");
    if (!w->f) {
        fail(name, strerror(errno));
        return -1;
    }
    if (fseeko(w->f, 0, SEEK_END) != 0 || (size = ftello(w->f)) < 0 || fseeko(w->f, 0, SEEK_SET) != 0) {
        fail(name, "can't find the length of the file");
        return -1;
    }
    if (fread(h, 1, 12, w->f) != 12 || memcmp(h, "RIFF", 4) != 0 || memcmp(h + 8, "WAVE", 4) != 0) {
        fail(name, "not a WAV file");
        return -1;
    }
    pos = 12;
    for (;;) {
        uint32_t len;
        off_t body;

        if (pos > size - 8 || fseeko(w->f, pos, SEEK_SET) != 0 || fread(h, 1, 8, w->f) != 8) {
            fail(name, have_fmt ? "no audio data in the file" : "no format header in the file");
            return -1;
        }
        len = le32(h + 4);
        body = pos + 8;
        if (memcmp(h, "data", 4) == 0) {
            uint64_t there = (uint64_t)(size - body);

            if (!have_fmt) {
                fail(name, "audio data before the format header");
                return -1;
            }
            if (len == 0 || len > there)
                len = there > UINT32_MAX ? UINT32_MAX : (uint32_t)there;
            w->data_start = body;
            w->frames = len / 2;
            w->left = w->frames;
            return 0;
        }
        if (memcmp(h, "fmt ", 4) == 0) {
            unsigned format;

            if (len < 16 || (uint64_t)len > (uint64_t)(size - body) || fread(h, 1, 16, w->f) != 16) {
                fail(name, "damaged format header");
                return -1;
            }
            format = le16(h);
            if (format == 0xFFFE && len >= 40) { /* extensible: the real format is further in */
                unsigned char ext[24];
                if (fread(ext, 1, 24, w->f) != 24) {
                    fail(name, "damaged format header");
                    return -1;
                }
                format = le16(ext + 8);
            }
            w->rate = le32(h + 4);
            if (format != 1 || le16(h + 2) != 1 || le16(h + 14) != 16 || le16(h + 12) != 2) {
                fail(name, "not 16-bit mono PCM");
                return -1;
            }
            if (w->rate < 4000 || w->rate > 192000) {
                fail(name, "sample rate out of range");
                return -1;
            }
            have_fmt = 1;
        }
        /* Chunks are padded to an even length. */
        if ((uint64_t)len + (len & 1) > (uint64_t)(size - body)) {
            fail(name, have_fmt ? "no audio data in the file" : "no format header in the file");
            return -1;
        }
        pos = body + (off_t)len + (off_t)(len & 1);
    }
}

static int wav_rewind(struct wav *w)
{
    w->left = w->frames;
    if (fseeko(w->f, w->data_start, SEEK_SET) != 0) {
        fail(w->name, "can't go back to the start");
        return -1;
    }
    return 0;
}

/* Reads up to n frames as floats in -1..1. Returns how many, 0 at the end,
 * -1 on a read error. A file that ends early just ends. */
static int wav_read(struct wav *w, float *out, int n)
{
    unsigned char raw[CHUNK * 2];
    size_t got;
    int i;

    if ((uint64_t)n > w->left)
        n = (int)w->left;
    if (n <= 0)
        return 0;
    got = fread(raw, 2, (size_t)n, w->f);
    if (got < (size_t)n) {
        if (ferror(w->f)) {
            fail(w->name, "read error");
            return -1;
        }
        w->left = 0; /* shorter than its header said */
    } else {
        w->left -= got;
    }
    for (i = 0; i < (int)got; i++)
        out[i] = (float)(int16_t)le16(raw + 2 * i) / 32768.0f;
    return (int)got;
}

/* ---- highpass ---- */

struct biquad {
    double b0, b1, b2, a1, a2, z1, z2;
};

static void highpass_init(struct biquad *q, double hz, double rate)
{
    const double pi = 3.14159265358979323846;
    double w0 = 2.0 * pi * hz / rate;
    double c = cos(w0), alpha = sin(w0) / (2.0 * 0.70710678118654752);
    double a0 = 1.0 + alpha;

    q->b0 = (1.0 + c) / 2.0 / a0;
    q->b1 = -(1.0 + c) / a0;
    q->b2 = q->b0;
    q->a1 = -2.0 * c / a0;
    q->a2 = (1.0 - alpha) / a0;
    q->z1 = q->z2 = 0.0;
}

static inline double biquad_step(struct biquad *q, double x)
{
    double y = q->b0 * x + q->z1;

    q->z1 = q->b1 * x - q->a1 * y + q->z2;
    q->z2 = q->b2 * x - q->a2 * y;
    return y;
}

/* ---- loudness of the speech on one side ---- */

struct span {
    double from, to; /* seconds */
};

static int skipped(const struct span *skips, int nskips, double t)
{
    int i;

    for (i = 0; i < nskips; i++)
        if (t >= skips[i].from && t < skips[i].to)
            return 1;
    return 0;
}

static int by_size(const void *a, const void *b)
{
    double x = *(const double *)a, y = *(const double *)b;

    return (x > y) - (x < y);
}

/* Mean power of the blocks that hold speech, in dBFS. Blocks under the
 * absolute gate are dropped, then those well under the average of what is
 * left: the pauses between sentences would otherwise pull the figure down,
 * more on a side that mostly listens. Last, blocks far above the median go:
 * one click on the line is not how loud the person speaks.
 * *found is 0 when nothing got through. */
static int measure(struct wav *w, const struct span *skips, int nskips, double *db, int *found)
{
    struct biquad hp;
    float buf[CHUNK];
    double *powers = NULL, *grown;
    size_t count = 0, room = 0, i, kept = 0;
    uint64_t block = (uint64_t)(w->rate * BLOCK_SECONDS + 0.5), in_block = 0, index = 0;
    double sum = 0.0, mean = 0.0, floor_power = pow(10.0, ABSOLUTE_GATE_DB / 10.0), gate, burst;
    int n, k, result = -1;

    *found = 0;
    *db = 0.0;
    highpass_init(&hp, HIGHPASS_HZ, w->rate);
    if (wav_rewind(w) != 0)
        return -1;
    while ((n = wav_read(w, buf, CHUNK)) > 0) {
        for (k = 0; k < n; k++) {
            double y = biquad_step(&hp, buf[k]);

            sum += y * y;
            if (++in_block == block) {
                double middle = ((double)index * (double)block + (double)block / 2.0) / w->rate;

                if (!skipped(skips, nskips, middle)) {
                    if (count == room) {
                        room = room ? room * 2 : 1024;
                        grown = realloc(powers, room * sizeof *powers);
                        if (!grown) {
                            fail(w->name, "out of memory");
                            goto out;
                        }
                        powers = grown;
                    }
                    powers[count++] = sum / (double)block;
                }
                index++;
                in_block = 0;
                sum = 0.0;
            }
        }
    }
    if (n < 0)
        goto out;
    result = 0;
    for (i = 0; i < count; i++)
        if (powers[i] > floor_power) {
            mean += powers[i];
            kept++;
        }
    if (!kept)
        goto out;
    gate = mean / (double)kept * pow(10.0, RELATIVE_GATE_DB / 10.0);
    kept = 0;
    for (i = 0; i < count; i++)
        if (powers[i] > floor_power && powers[i] >= gate)
            powers[kept++] = powers[i]; /* kept <= i: the list is packed in place */
    qsort(powers, kept, sizeof *powers, by_size);
    burst = powers[kept / 2] * pow(10.0, BURST_DB / 10.0);
    mean = 0.0;
    count = kept;
    kept = 0;
    for (i = 0; i < count && powers[i] <= burst; i++) {
        mean += powers[i];
        kept++;
    }
    *db = 10.0 * log10(mean / (double)kept);
    *found = 1;
out:
    free(powers);
    return result;
}

/* ---- limiter ----
 *
 * Looks ahead by `look` samples. For each sample it works out the gain that
 * would keep it under the ceiling, takes the lowest of those over the window
 * (so the gain is already down when the peak arrives), lets it rise again
 * slowly, and averages the result over the same window so it never steps.
 * The output is the input delayed by `look` samples.
 */
struct limiter {
    int look, pos, head, tail, room;
    uint64_t n;
    float *delay, *smooth;
    float *dq_value;
    uint64_t *dq_index;
    double sum, held, release, lowest;
};

static int limiter_init(struct limiter *l, double rate)
{
    int i;

    memset(l, 0, sizeof *l);
    l->look = (int)(rate * LOOKAHEAD_SECONDS + 0.5);
    if (l->look < 1)
        l->look = 1;
    l->room = l->look + 2;
    l->delay = calloc((size_t)l->look, sizeof *l->delay);
    l->smooth = malloc((size_t)l->look * sizeof *l->smooth);
    l->dq_value = malloc((size_t)l->room * sizeof *l->dq_value);
    l->dq_index = malloc((size_t)l->room * sizeof *l->dq_index);
    if (!l->delay || !l->smooth || !l->dq_value || !l->dq_index)
        return -1;
    for (i = 0; i < l->look; i++)
        l->smooth[i] = 1.0f;
    l->sum = l->look;
    l->held = 1.0;
    l->lowest = 1.0;
    l->release = 1.0 - exp(-1.0 / (rate * RELEASE_SECONDS));
    return 0;
}

static void limiter_free(struct limiter *l)
{
    free(l->delay);
    free(l->smooth);
    free(l->dq_value);
    free(l->dq_index);
}

static inline float limiter_step(struct limiter *l, float x)
{
    float mag = fabsf(x), need = mag > (float)CEILING ? (float)CEILING / mag : 1.0f, out;
    double low, gain;

    /* Sliding minimum over this sample and the `look` before it. */
    while (l->head != l->tail && l->dq_value[(l->tail + l->room - 1) % l->room] >= need)
        l->tail = (l->tail + l->room - 1) % l->room;
    l->dq_value[l->tail] = need;
    l->dq_index[l->tail] = l->n;
    l->tail = (l->tail + 1) % l->room;
    if (l->dq_index[l->head] + (uint64_t)l->look < l->n)
        l->head = (l->head + 1) % l->room;
    low = l->dq_value[l->head];

    /* Down at once, up slowly; never above what the window needs. */
    l->held = low < l->held ? low : l->held + (low - l->held) * l->release;

    l->sum += l->held - l->smooth[l->pos];
    l->smooth[l->pos] = (float)l->held;
    gain = l->sum / l->look;
    if (gain > 1.0)
        gain = 1.0;
    if (gain < l->lowest)
        l->lowest = gain;

    out = l->delay[l->pos] * (float)gain;
    l->delay[l->pos] = x;
    l->pos = (l->pos + 1) % l->look;
    l->n++;
    return out;
}

/* ---- output ---- */

static void put32(unsigned char *p, uint32_t v)
{
    p[0] = (unsigned char)v;
    p[1] = (unsigned char)(v >> 8);
    p[2] = (unsigned char)(v >> 16);
    p[3] = (unsigned char)(v >> 24);
}

static int write_header(FILE *f, uint32_t rate, uint32_t bytes)
{
    unsigned char h[44];

    memcpy(h, "RIFF", 4);
    put32(h + 4, 36 + bytes);
    memcpy(h + 8, "WAVEfmt ", 8);
    put32(h + 16, 16);
    h[20] = 1; h[21] = 0; /* PCM */
    h[22] = 1; h[23] = 0; /* mono */
    put32(h + 24, rate);
    put32(h + 28, rate * 2);
    h[32] = 2; h[33] = 0;
    h[34] = 16; h[35] = 0;
    memcpy(h + 36, "data", 4);
    put32(h + 40, bytes);
    return fwrite(h, 1, 44, f) == 44 ? 0 : -1;
}

/* ---- arguments ---- */

static int parse_span(const char *text, struct span *s)
{
    char *end;

    errno = 0;
    s->from = strtod(text, &end);
    if (end == text || *end != '-' || errno)
        return -1;
    text = end + 1;
    s->to = strtod(text, &end);
    if (end == text || *end != '\0' || errno)
        return -1;
    if (!(s->from >= 0.0) || !(s->to > s->from) || !isfinite(s->to))
        return -1;
    return 0;
}

static void usage(FILE *to)
{
    fprintf(to,
            "usage: %s -o out.wav [-t dBFS] [--skip from-to ...] side1.wav [side2.wav ...]\n"
            "  -o file         where the levelled mix goes (written as file.part, then renamed)\n"
            "  -t dBFS         loudness to bring each side's speech to (default %.0f)\n"
            "  --skip from-to  seconds to leave out when measuring, e.g. hold music; may be repeated\n"
            "Inputs: 16-bit mono PCM WAV files of one sample rate, one per side of the call.\n",
            prog, DEFAULT_TARGET_DB);
}

int main(int argc, char **argv)
{
    struct wav in[MAX_INPUTS];
    struct biquad hp[MAX_INPUTS];
    struct limiter lim[MAX_INPUTS], master;
    struct span skips[MAX_SKIPS];
    double gain[MAX_INPUTS], target = DEFAULT_TARGET_DB;
    const char *out_name = NULL;
    char *part = NULL;
    FILE *out = NULL;
    float buf[MAX_INPUTS][CHUNK];
    unsigned char raw[CHUNK * 2];
    uint64_t longest = 0, total, done = 0, written = 0;
    int nin = 0, nskips = 0, i, k, status = 1, opened = 0, limiters = 0, have_master = 0;
    int delay;

    for (i = 1; i < argc; i++) {
        const char *a = argv[i];

        if (!strcmp(a, "-h") || !strcmp(a, "--help")) {
            usage(stdout);
            return 0;
        } else if (!strcmp(a, "--version")) {
            printf("%s %s\n", prog, VERSION);
            return 0;
        } else if (!strcmp(a, "-o") && i + 1 < argc) {
            out_name = argv[++i];
        } else if ((!strcmp(a, "-t") || !strcmp(a, "--target")) && i + 1 < argc) {
            char *end;

            target = strtod(argv[++i], &end);
            if (end == argv[i] || *end || !(target <= -3.0) || !(target >= -60.0)) {
                fprintf(stderr, "%s: the target must be between -60 and -3 dBFS\n", prog);
                return 2;
            }
        } else if (!strcmp(a, "--skip") && i + 1 < argc) {
            if (nskips == MAX_SKIPS || parse_span(argv[++i], &skips[nskips]) != 0) {
                fprintf(stderr, "%s: --skip wants seconds as from-to, e.g. 12.5-940 (at most %d of them)\n", prog,
                        MAX_SKIPS);
                return 2;
            }
            nskips++;
        } else if (!strcmp(a, "--")) {
            for (i++; i < argc && nin < MAX_INPUTS + 1; i++)
                argv[nin++ + 1] = argv[i];
            break;
        } else if (a[0] == '-' && a[1]) {
            usage(stderr);
            return 2;
        } else {
            if (nin <= MAX_INPUTS)
                argv[nin + 1] = argv[i]; /* inputs are kept at the front of argv */
            nin++;
        }
    }
    if (!out_name || nin < 1 || nin > MAX_INPUTS) {
        if (nin > MAX_INPUTS)
            fprintf(stderr, "%s: at most %d inputs\n", prog, MAX_INPUTS);
        usage(stderr);
        return 2;
    }

    for (i = 0; i < nin; i++) {
        if (wav_open(&in[i], argv[i + 1]) != 0) {
            opened = i + 1;
            goto done;
        }
        opened = i + 1;
        if (in[i].rate != in[0].rate) {
            fail(in[i].name, "sample rate differs from the first input");
            goto done;
        }
        if (in[i].frames > longest)
            longest = in[i].frames;
    }
    if (longest == 0) {
        fail(out_name, "the inputs hold no audio");
        goto done;
    }
    if (longest > (UINT32_MAX - 36) / 2) {
        fail(out_name, "too long for a WAV file");
        goto done;
    }

    /* First pass: how loud is the speech on each side? */
    for (i = 0; i < nin; i++) {
        double db, g;
        int found;

        if (measure(&in[i], skips, nskips, &db, &found) != 0)
            goto done;
        if (!found) {
            gain[i] = 1.0;
            printf("input %d: no speech found, left as it is\n", i + 1);
            continue;
        }
        g = target - db;
        if (g > MAX_GAIN_DB)
            g = MAX_GAIN_DB;
        if (g < MIN_GAIN_DB)
            g = MIN_GAIN_DB;
        gain[i] = pow(10.0, g / 20.0);
        printf("input %d: speech at %.1f dBFS, gain %+.1f dB\n", i + 1, db, g);
    }

    /* Second pass: filter, gain, limit each side, add, limit the sum. */
    for (i = 0; i < nin; i++) {
        highpass_init(&hp[i], HIGHPASS_HZ, in[i].rate);
        if (wav_rewind(&in[i]) != 0)
            goto done;
        if (limiter_init(&lim[i], in[i].rate) != 0) {
            limiters = i + 1;
            fail(out_name, "out of memory");
            goto done;
        }
        limiters = i + 1;
    }
    have_master = 1;
    if (limiter_init(&master, in[0].rate) != 0) {
        fail(out_name, "out of memory");
        goto done;
    }
    delay = lim[0].look + master.look; /* samples the two limiters hold back */

    part = malloc(strlen(out_name) + 6);
    if (!part) {
        fail(out_name, "out of memory");
        goto done;
    }
    sprintf(part, "%s.part", out_name);
    out = fopen(part, "wb");
    if (!out) {
        fail(part, strerror(errno));
        goto done;
    }
    if (write_header(out, in[0].rate, (uint32_t)(longest * 2)) != 0) {
        fail(part, "write error");
        goto done;
    }

    total = longest + (uint64_t)delay;
    while (done < total) {
        int want = total - done > CHUNK ? CHUNK : (int)(total - done), fill = 0;

        for (i = 0; i < nin; i++) {
            int got = wav_read(&in[i], buf[i], want);

            if (got < 0)
                goto done;
            for (k = got; k < want; k++)
                buf[i][k] = 0.0f; /* past the end of this side, and the tail that empties the limiters */
        }
        for (k = 0; k < want; k++) {
            float mix = 0.0f, y;
            long v;

            for (i = 0; i < nin; i++)
                mix += limiter_step(&lim[i], (float)(biquad_step(&hp[i], buf[i][k]) * gain[i]));
            y = limiter_step(&master, mix);
            if (done + (uint64_t)k < (uint64_t)delay)
                continue; /* what the limiters gave out before the first real sample reached them */
            v = lrintf(y * 32767.0f);
            if (v > 32767)
                v = 32767;
            if (v < -32768)
                v = -32768;
            raw[2 * fill] = (unsigned char)(v & 0xFF);
            raw[2 * fill + 1] = (unsigned char)((v >> 8) & 0xFF);
            fill++;
        }
        if (fill && fwrite(raw, 2, (size_t)fill, out) != (size_t)fill) {
            fail(part, "write error");
            goto done;
        }
        written += (uint64_t)fill;
        done += (uint64_t)want;
    }
    if (written != longest || fflush(out) != 0 || ferror(out)) {
        fail(part, "write error");
        goto done;
    }
    if (fclose(out) != 0) {
        out = NULL;
        fail(part, "write error");
        goto done;
    }
    out = NULL;
    if (rename(part, out_name) != 0) {
        fail(out_name, strerror(errno));
        goto done;
    }
    {
        double lowest = master.lowest;

        for (i = 0; i < nin; i++)
            if (lim[i].lowest < lowest)
                lowest = lim[i].lowest;
        printf("output: %.1f seconds at %u Hz, limiter took off up to %.1f dB\n", (double)longest / in[0].rate,
               (unsigned)in[0].rate, fabs(20.0 * log10(lowest > 1e-6 ? lowest : 1e-6)));
    }
    status = 0;

done:
    if (out)
        fclose(out);
    if (status != 0 && part)
        remove(part);
    free(part);
    for (i = 0; i < limiters; i++)
        limiter_free(&lim[i]);
    if (have_master)
        limiter_free(&master);
    for (i = 0; i < opened; i++)
        if (in[i].f)
            fclose(in[i].f);
    return status;
}
