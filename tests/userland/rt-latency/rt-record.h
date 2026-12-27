/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* rt-record.h - sample records of the Milk-V Duo measurement fixtures (I0).
 *
 * One record is five little-endian 32-bit words: the sequence number, then
 * t1 - t0, t2 - t0, t2b - t0 and t3 - t0. An unused word is REC_NONE. Records
 * stay in memory during the timed loop and are printed after it:
 *
 *   RECORDS begin metric=M4 variant=- count=10000 warmup=1000 unit=cycle
 *   R <up to 76 base64 characters>
 *   C <block> <CRC-32 of the block's bytes>
 *   RECORDS end metric=M4 blocks=49
 *
 * A block is 4096 bytes, the last one what is left. The ThreadX fixtures print
 * the same format, and scripts/milkv-duo/decode-samples.py reads both.
 */

#ifndef RT_LATENCY_RT_RECORD_H
#define RT_LATENCY_RT_RECORD_H

#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/rtmux-core.h>

#define REC_NONE 0xffffffffU
#define REC_WARMUP 1000
#define REC_BLOCK 4096

struct rt_record {
    uint32_t seq, d1, d2, d2b, d3;
};

static inline uint64_t rec_cycle(void)
{
    uint64_t v;

    __asm__ volatile("rdcycle %0" : "=r"(v));
    return v;
}

static inline uint64_t rec_time(void)
{
    uint64_t v;

    __asm__ volatile("rdtime %0" : "=r"(v));
    return v;
}

static inline uint64_t rec_instret(void)
{
    uint64_t v;

    __asm__ volatile("rdinstret %0" : "=r"(v));
    return v;
}

/* A span as a record word: one that does not fit saturates below REC_NONE, so
 * it can not pass for an unused word.
 */
static inline uint32_t rec_span(uint64_t d)
{
    return d >= REC_NONE ? REC_NONE - 1 : (uint32_t) d;
}

/* Every page is written here, so the timed loop takes no page fault. */
static inline struct rt_record *rec_alloc(size_t n)
{
    struct rt_record *r = malloc(n * sizeof *r);

    if (r)
        memset(r, 0xff, n * sizeof *r);
    else
        printf("rt-record: FAIL no memory for %zu records\n", n);
    return r;
}

static inline int rec_priority(int priority)
{
    struct sched_param sp = {.sched_priority = priority};

    if (__sched_set(0, 0, SCHED_FIFO, &sp) != -1)
        return 0;
    printf("rt-record: FAIL priority %d: %s\n", priority, strerror(errno));
    return -1;
}

/* --samples=N and the like; 1 when a is that option with a number above 0. */
static inline int rec_option(const char *a, const char *name, unsigned *out)
{
    size_t n = strlen(name);
    char *end;
    unsigned long v;

    if (strncmp(a, name, n) != 0)
        return 0;
    v = strtoul(a + n, &end, 0);
    if (end == a + n || *end || v == 0 || v > 100000000UL)
        return 0;
    *out = (unsigned) v;
    return 1;
}

static inline int rec_write(const char *p, size_t n)
{
    while (n) {
        ssize_t w = write(STDOUT_FILENO, p, n);

        if (w <= 0)
            return -1;
        p += w;
        n -= (size_t) w;
    }
    return 0;
}

static inline uint32_t rec_crc32(const unsigned char *p, size_t n)
{
    uint32_t c = 0xffffffffU;

    while (n--) {
        c ^= *p++;
        for (int i = 0; i < 8; i++)
            c = (c >> 1) ^ (0xedb88320U & (0U - (c & 1)));
    }
    return ~c;
}

/* Returns 0, or -1 when the console did not take it all. */
static inline int rec_print(const char *metric,
                            const char *variant,
                            const char *unit,
                            const struct rt_record *r,
                            size_t count,
                            unsigned warmup)
{
    static const char digit[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    const unsigned char *p = (const unsigned char *) r;
    size_t left = count * sizeof *r, block = 0;
    /* A block of lines at once: one system call instead of a hundred. */
    static char text[REC_BLOCK / 57 * 81 + 200];
    /* On an instrumented kernel, hold the 1 s report back: its lines come from
     * the timer interrupt and would land inside ours.
     */
    struct _cost_calib quiet = {.op = _COST_CALIB_STAMP_ARM,
                                .value = _COST_CALIB_STAMP_QUIET};

    fflush(stdout);
    (void) thread_ctl(RTMUX_TCTL_COST_CALIB, &quiet);
    printf("RECORDS begin metric=%s variant=%s count=%zu warmup=%u unit=%s\n",
           metric, variant, count, warmup, unit);
    fflush(stdout);
    for (; left; block++) {
        size_t n = left < REC_BLOCK ? left : REC_BLOCK, used = 0;

        for (size_t at = 0; at < n; at += 57) {
            size_t len = n - at < 57 ? n - at : 57;

            text[used++] = 'R';
            text[used++] = ' ';
            for (size_t i = 0; i < len; i += 3) {
                const unsigned char *b = p + at + i;
                size_t have = len - i;
                uint32_t v = (uint32_t) b[0] << 16 |
                             (have > 1 ? (uint32_t) b[1] << 8 : 0) |
                             (have > 2 ? (uint32_t) b[2] : 0);

                text[used++] = digit[v >> 18];
                text[used++] = digit[v >> 12 & 63];
                text[used++] = have > 1 ? digit[v >> 6 & 63] : '=';
                text[used++] = have > 2 ? digit[v & 63] : '=';
            }
            text[used++] = '\n';
        }
        used += (size_t) snprintf(text + used, sizeof text - used,
                                  "C %zu %08x\n", block, rec_crc32(p, n));
        if (rec_write(text, used))
            return -1;
        p += n;
        left -= n;
    }
    printf("RECORDS end metric=%s blocks=%zu\n", metric, block);
    fflush(stdout);
    quiet.value = _COST_CALIB_STAMP_OFF;
    (void) thread_ctl(RTMUX_TCTL_COST_CALIB, &quiet);
    return 0;
}

/* Load L1: one thread spinning at the lowest priority. load_stop() reports the
 * instructions it retired; 0 means the fixture never left the processor.
 */
static volatile int rec_load_run;
static volatile uint64_t rec_load_instret;

static void *rec_load_thread(void *arg)
{
    (void) arg;
    if (rec_priority(1))
        return (void *) 1;
    while (rec_load_run) {
        /* instret counts the whole hart, so take it over a stretch in which a
         * switch would show as a jump of the time counter.
         */
        uint64_t t = rec_time(), i = rec_instret();

        for (volatile int k = 0; k < 64; k++)
            ;
        i = rec_instret() - i;
        if (rec_time() - t < 250)
            rec_load_instret += i;
    }
    return NULL;
}

static inline int rec_load_start(pthread_t *t)
{
    int rc;

    rec_load_run = 1;
    rc = pthread_create(t, NULL, rec_load_thread, NULL);
    if (rc)
        printf("rt-record: FAIL load thread: %s\n", strerror(rc));
    return rc ? -1 : 0;
}

static inline void rec_load_stop(pthread_t t)
{
    rec_load_run = 0;
    (void) pthread_join(t, NULL);
    printf("LOAD L1 instret=%llu\n", (unsigned long long) rec_load_instret);
}

#endif
