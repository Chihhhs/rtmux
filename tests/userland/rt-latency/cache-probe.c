/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* cache-probe - miss rates of the L1 caches against working-set size and
 * against the number of lines that share a physical set index (task B).
 *
 * Needs an instrumented kernel (RTMUX_TCTL_COST_CALIB gives the physical
 * addresses) and rtmux.cycles=1 rtmux.hpm=1. With --no-hpm every miss count is
 * 0, which checks the program on QEMU and nothing else.
 *
 * Exit status: 0 done, 1 failed, 3 the kernel has no physical-address query.
 *
 *   cache-probe: lines alloc=<0|1> cache=<i|d> pa=<hex> count=<n>
 *   cache-probe: row cache=<i|d> sweep=<size|conflict|alu> sets=<n> x=<n>
 *                alloc=<0|1> rep=<n> accesses=<n> misses=<n>
 *
 * scripts/milkv-duo/cache-fit.py reads the rows.
 */

#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/rtmux-core.h>

#define LINE 64
#define PAGE 4096
#define LINES_PER_PAGE (PAGE / LINE)
#define ACCESSES 10000
#define REPS 30
#define MAX_WS (256 * 1024)
#define MAX_WAYS 9
#define COLOURS 16 /* page frames modulo 64 KiB, the largest way tested */
/* Enough pages that MAX_WAYS of them share a colour in any allocation. */
#define POOL_PAGES 512
#define POOL_BYTES (POOL_PAGES * PAGE)

static const unsigned set_counts[] = {64, 128, 256, 512, 1024};

extern void cache_chase_i(const uintptr_t *targets);
extern void cache_chase_ret(void);
extern const unsigned char cache_chase_slot[LINE];

static int hpm = 1;
static uint64_t rng = 20261217;

static uint32_t rnd(uint32_t n)
{
    rng ^= rng >> 12;
    rng ^= rng << 25;
    rng ^= rng >> 27;
    return (uint32_t) ((rng * 0x2545f4914f6cdd1dULL) >> 32) % n;
}

static inline uint64_t misses(int code)
{
    uint64_t v;

    if (!hpm)
        return 0;
    if (code)
        __asm__ volatile("csrr %0, hpmcounter3" : "=r"(v));
    else
        __asm__ volatile("csrr %0, hpmcounter4" : "=r"(v));
    return v;
}

struct pool {
    unsigned char *base;
    uint64_t pa[POOL_PAGES];
    int code;
    int alloc;
};

static int pool_init(struct pool *p, int code, int alloc)
{
    p->code = code;
    p->alloc = alloc;
    p->base = mmap(NULL, POOL_BYTES, PROT_READ | PROT_WRITE,
                   MAP_PRIVATE | MAP_ANON, NOFD, 0);
    if (p->base == MAP_FAILED) {
        printf("cache-probe: FAIL mmap: %s\n", strerror(errno));
        return 1;
    }
    memset(p->base, 0, POOL_BYTES);
    if (code) {
        for (size_t o = 0; o < POOL_BYTES; o += LINE)
            memcpy(p->base + o, cache_chase_slot, LINE);
        if (mprotect(p->base, POOL_BYTES, PROT_READ | PROT_EXEC)) {
            printf("cache-probe: FAIL mprotect: %s\n", strerror(errno));
            return 1;
        }
        __asm__ volatile("fence.i" ::: "memory");
    }
    for (int i = 0; i < POOL_PAGES; i++) {
        struct _cost_calib c = {
            .op = _COST_CALIB_PHYS,
            .addr = (uint64_t) (uintptr_t) (p->base + (size_t) i * PAGE),
        };

        if (thread_ctl(RTMUX_TCTL_COST_CALIB, &c) == -1) {
            if (errno == EINVAL) {
                printf(
                    "cache-probe: UNSUPPORTED kernel without "
                    "CONFIG_INSTRUMENTATION\n");
                return 3;
            }
            printf("cache-probe: FAIL physical address: %s\n", strerror(errno));
            return 1;
        }
        p->pa[i] = c.result;
    }
    return 0;
}

static uint32_t line_off[MAX_WS / LINE];        /* offsets into the pool */
static uintptr_t targets[ACCESSES + 1];         /* measured instruction chase */
static uintptr_t warm[2 * (MAX_WS / LINE) + 1]; /* two passes before it */

static uint64_t line_pa(const struct pool *p, unsigned i)
{
    return p->pa[line_off[i] / PAGE] + line_off[i] % PAGE;
}

/* The physical address of every line in use, once per case. Consecutive lines
 * share a row: one row each would take minutes at 115200 baud.
 */
static void print_lines(const struct pool *p, unsigned n)
{
    for (unsigned i = 0, k; i < n; i += k) {
        for (k = 1; i + k < n && line_pa(p, i + k) == line_pa(p, i) + k * LINE;
             k++)
            ;
        printf("cache-probe: lines alloc=%d cache=%c pa=%llx count=%u\n",
               p->alloc, p->code ? 'i' : 'd',
               (unsigned long long) line_pa(p, i), k);
    }
}

/* A fresh random cycle over the n lines, two passes to warm up, then ACCESSES
 * accesses. Returns the misses of the last part.
 */
static uint64_t chase(const struct pool *p, unsigned n)
{
    uint64_t m0, m1;

    for (unsigned i = n - 1; i > 0; i--) {
        unsigned j = rnd(i + 1);
        uint32_t t = line_off[i];

        line_off[i] = line_off[j];
        line_off[j] = t;
    }
    if (p->code) {
        for (unsigned i = 0; i < 2 * n; i++)
            warm[i] = (uintptr_t) p->base + line_off[i % n];
        warm[2 * n] = (uintptr_t) cache_chase_ret;
        for (unsigned i = 0; i < ACCESSES; i++)
            targets[i] = (uintptr_t) p->base + line_off[i % n];
        targets[ACCESSES] = (uintptr_t) cache_chase_ret;
        cache_chase_i(warm);
        m0 = misses(1);
        cache_chase_i(targets);
        m1 = misses(1);
    } else {
        void **q;

        for (unsigned i = 0; i < n; i++)
            *(void **) (p->base + line_off[i]) =
                p->base + line_off[(i + 1) % n];
        q = (void **) (p->base + line_off[0]);
        for (unsigned i = 0; i < 2 * n; i++)
            q = *(void *volatile *) q;
        m0 = misses(0);
        for (unsigned i = 0; i < ACCESSES; i++)
            q = *(void *volatile *) q;
        m1 = misses(0);
        __asm__ volatile("" ::"r"(q));
    }
    return m1 - m0;
}

static void run_case(const struct pool *p,
                     const char *sweep,
                     unsigned sets,
                     unsigned x,
                     unsigned n)
{
    print_lines(p, n);
    for (int rep = 0; rep < REPS; rep++) {
        uint64_t m = chase(p, n);

        printf(
            "cache-probe: row cache=%c sweep=%s sets=%u x=%u alloc=%d "
            "rep=%d accesses=%d misses=%llu\n",
            p->code ? 'i' : 'd', sweep, sets, x, p->alloc, rep, ACCESSES,
            (unsigned long long) m);
    }
}

/* Pages with frame colours 0, 1, 2, ... in turn: a working set then covers the
 * sets of any way size up to 64 KiB evenly, and only its size matters.
 */
static int size_sweep(const struct pool *p)
{
    static uint16_t order[MAX_WS / PAGE];
    unsigned char used[POOL_PAGES] = {0};

    for (unsigned k = 0; k < MAX_WS / PAGE; k++) {
        int i;

        for (i = 0; i < POOL_PAGES; i++)
            if (!used[i] && p->pa[i] / PAGE % COLOURS == k % COLOURS)
                break;
        if (i == POOL_PAGES) {
            printf("cache-probe: FAIL too few pages of colour %u\n",
                   k % COLOURS);
            return -1;
        }
        used[i] = 1;
        order[k] = (uint16_t) i;
    }
    for (unsigned ws = 4096; ws <= MAX_WS; ws *= 2) {
        for (unsigned i = 0; i < ws / LINE; i++)
            line_off[i] = (uint32_t) order[i / LINES_PER_PAGE] * PAGE +
                          i % LINES_PER_PAGE * LINE;
        run_case(p, "size", 0, ws, ws / LINE);
    }
    return 0;
}

static int conflict_sweep(const struct pool *p, unsigned sets)
{
    /* Mid-page, away from the lines the program and its stack favour. */
    unsigned idx = sets / 2 + 5;
    uint32_t pick[MAX_WAYS];
    unsigned n = 0;

    for (uint32_t o = 0; o < POOL_BYTES && n < MAX_WAYS; o += LINE)
        if ((p->pa[o / PAGE] + o % PAGE) / LINE % sets == idx)
            pick[n++] = o;
    if (n < MAX_WAYS) {
        printf("cache-probe: FAIL %u lines for %u sets\n", n, sets);
        return -1;
    }
    for (unsigned k = 1; k <= MAX_WAYS; k++) {
        memcpy(line_off, pick, k * sizeof pick[0]);
        run_case(p, "conflict", sets, k, k);
    }
    return 0;
}

/* No memory access: what the counters show here is noise. */
static void alu(void)
{
    for (int rep = 0; rep < REPS; rep++) {
        for (int code = 0; code < 2; code++) {
            uint64_t m0 = misses(code), n = ACCESSES;

            __asm__ volatile("1: addi %0, %0, -1\n bnez %0, 1b" : "+r"(n));
            printf(
                "cache-probe: row cache=%c sweep=alu sets=0 x=0 alloc=0 "
                "rep=%d accesses=%d misses=%llu\n",
                code ? 'i' : 'd', rep, ACCESSES,
                (unsigned long long) (misses(code) - m0));
        }
    }
}

int main(int argc, char **argv)
{
    static struct pool pools[4]; /* all live at once, so all differ */

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--no-hpm")) {
            hpm = 0;
        } else {
            printf("usage: cache-probe [--no-hpm]\n");
            return 2;
        }
    }
    for (int i = 0; i < 4; i++) {
        int rc = pool_init(&pools[i], i & 1, i / 2);

        if (rc)
            return rc;
    }
    alu();
    for (int i = 0; i < 4; i++) {
        if (size_sweep(&pools[i]))
            return 1;
        for (unsigned s = 0; s < sizeof set_counts / sizeof set_counts[0]; s++)
            if (conflict_sweep(&pools[i], set_counts[s]))
                return 1;
    }
    return 0;
}
