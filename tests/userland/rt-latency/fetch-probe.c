/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* fetch-probe - experiments on the seven properties of cache-model.tsv, and on
 * LR/SC and machine-mode interrupts (task B).
 *
 *   fetch-probe [--reps=128] [--windows=10000] [--only=<test>|trace]
 *               [--no-hpm] [--no-instret]
 *
 * Needs an instrumented kernel (physical addresses) and rtmux.cycles=1
 * rtmux.hpm=1, which run.sh sets; without them a counter read kills the process.
 * It judges nothing: scripts/milkv-duo/fetch-report.py reads the rows.
 * docs/wcet/hw-properties.md says what each test shows and what it can not show.
 *
 * Most tests ask whether a line is in the instruction cache: evict it, let
 * something happen, wait, then jump to it and see if event 0x02 advanced.
 *
 *   fetch-probe: run reps=<n> hpm=<0|1> instret=<0|1> colours=<n> only=<t|->
 *   fetch-probe: pages va=<hex> pa=<hex> count=<n>
 *   fetch-probe: row test=<t> at=<pool offset> a=<c,i,d,x,y> p=<c:i>,...
 *   fetch-probe: trace lines=<n> at=<pool offset> seq=<digits> miss=<0|1 each>
 *   fetch-probe: stat test=<t> kept=<n> disturbed=<n>
 *   fetch-probe: csr|window|lrsc ...
 *   fetch-probe: end rows=<n> crc=<CRC-32 of the row and trace lines>
 *
 * a is the step under test and p the probes after it, as struct fetch_res. Lines
 * of straight code are probed from the last one down. Each of them stamps, so the
 * cycles of such a probe are those to the last line of the code. A
 * sample counts only if instret grew as in an undisturbed one, so an interrupt
 * in it rejects it. --no-hpm and --no-instret are for QEMU, where no figure means
 * anything; the report refuses them.
 *
 * Exit status: 0 done, 1 failed, 3 not possible on this machine or kernel.
 */

#include <fcntl.h>
#include <sys/mman.h>

#include "cost-calib.h"
#include "fetch-probe.h"
#include "rt-record.h"

#define POOL_PAGES 512U
#define DATA_PAGES 2048U
#define SWEEP 2048U
#define STRIDE (FP_PAGE + FP_LINE) /* another page and another set each time */
#define MEGA (2UL * 1024 * 1024)
#define EVICT 12U /* lines that replace one; enough for FIFO up to 6 ways */
#define MATES (EVICT + 6U)
#define PLACES 2U
#define ALIASES 9U /* 1, 2, 4, ... 256 pages apart */
#define TRAIN 6U
#define TRACE 64U
#define MAX_OPS 2048U
#define MAX_PROBES 16U

struct counter_raw {
    uint64_t instret, cycle, time;
};
extern void counter_loop(uint64_t n, struct counter_raw *r);

static int hpm = 1, instret = 1;
static unsigned reps = 128, colours;
static uint64_t rng = 20261217;

static unsigned char *pool, *data;
static uint64_t dirty[SWEEP][FP_LINE / 8] __attribute__((aligned(FP_LINE)));
static uint64_t pool_pa[POOL_PAGES];
static unsigned char used[POOL_PAGES]; /* holds no slots: a shape 1, split() 2 */
static fetch_engine_fn *engine;
static uintptr_t op_wait, op_load, op_store;

static struct fetch_op ops[MAX_OPS];
static struct fetch_res res[MAX_OPS];
static unsigned n_ops, action, probes[MAX_PROBES], n_probes;

static const char *only;
static unsigned total_rows;
static uint32_t crc = 0xffffffffU;
static char text[65536];
static size_t text_used;

static unsigned rnd(unsigned n)
{
    rng ^= rng >> 12;
    rng ^= rng << 25;
    rng ^= rng >> 27;
    return (unsigned) ((rng * 0x2545f4914f6cdd1dULL) >> 32) % n;
}

/* ---- output: kept in memory while a test runs */

static int flush(void)
{
    fflush(stdout);
    if (rec_write(text, text_used)) {
        printf("fetch-probe: FAIL the console did not take the rows\n");
        return -1;
    }
    text_used = 0;
    return 0;
}

/* The line at the end of text is complete. */
static int row_done(size_t n)
{
    const unsigned char *p = (const unsigned char *) text + text_used;

    for (size_t k = 0; k < n; k++) {
        crc ^= p[k];
        for (int i = 0; i < 8; i++)
            crc = (crc >> 1) ^ (0xedb88320U & (0U - (crc & 1)));
    }
    text_used += n;
    total_rows++;
    return text_used > sizeof text - 1024 ? flush() : 0;
}

/* ---- the pool */

static int physical(const void *va, uint64_t *pa)
{
    struct _cost_calib c = {.op = _COST_CALIB_PHYS,
                            .addr = (uint64_t) (uintptr_t) va};

    if (thread_ctl(RTMUX_TCTL_COST_CALIB, &c) != -1) {
        *pa = c.result;
        return 0;
    }
    if (errno == EINVAL) {
        printf("fetch-probe: UNSUPPORTED kernel without CONFIG_INSTRUMENTATION\n");
        return 3;
    }
    printf("fetch-probe: FAIL physical address: %s\n", strerror(errno));
    return 1;
}

static unsigned char *map(size_t n)
{
    void *p = mmap(NULL, n, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, NOFD,
                   0);

    if (p == MAP_FAILED) {
        printf("fetch-probe: FAIL mmap of %zu: %s\n", n, strerror(errno));
        return NULL;
    }
    memset(p, 0, n);
    return p;
}

/* One page in each 2 MiB gets other rights, so that no large page maps the rest. */
static int split(unsigned char *base, size_t n)
{
    uintptr_t end = (uintptr_t) base + n;

    for (uintptr_t at = (uintptr_t) base; at < end; at = (at & ~(MEGA - 1)) + MEGA)
        if (mprotect((void *) at, FP_PAGE, PROT_READ))
            return -1;
    return 0;
}

/* Two lines at one offset in two such pages share a set of the instruction cache,
 * if it is indexed by the virtual address (C906 manual, 7.1) or by the physical
 * one, and one way is no larger than colours pages.
 */
static int mates(unsigned a, unsigned b)
{
    return ((uintptr_t) pool / FP_PAGE + a) % colours ==
               ((uintptr_t) pool / FP_PAGE + b) % colours &&
           pool_pa[a] / FP_PAGE % colours == pool_pa[b] / FP_PAGE % colours;
}

/* The pages with slots that can evict a line of page a: how many, up to max. */
static unsigned evictors(unsigned a, unsigned *out, unsigned max)
{
    unsigned n = 0;

    for (unsigned i = 0; i < POOL_PAGES && n < max; i++)
        if (i != a && !used[i] && mates(a, i))
            out[n++] = i;
    return n;
}

/* A random free page that has enough evictors, or -1. */
static int pick(void)
{
    unsigned list[MATES], from = rnd(POOL_PAGES);

    for (unsigned k = 0; k < POOL_PAGES; k++) {
        unsigned i = (from + k) % POOL_PAGES;

        if (!used[i] && evictors(i, list, MATES) == MATES)
            return (int) i;
    }
    return -1;
}

static unsigned char *line(unsigned page, unsigned l)
{
    return pool + page * FP_PAGE + l * FP_LINE;
}

#define MAX_SHAPES 20U
static unsigned place[MAX_SHAPES][PLACES], alias[ALIASES], engine_page;

static int put(unsigned page, const unsigned char *image, unsigned n)
{
    for (unsigned i = 0; i < n; i++)
        if (page + i >= POOL_PAGES || used[page + i])
            return -1;
    memcpy(line(page, 0), image, (size_t) n * FP_PAGE);
    memset(used + page, 1, n);
    return 0;
}

static const struct fetch_shape *shape(const char *name)
{
    for (const struct fetch_shape *s = fetch_shapes; s < fetch_shapes_end; s++)
        if (!strcmp(s->name, name))
            return s;
    return NULL;
}

static unsigned where(const char *name, unsigned k)
{
    return place[shape(name) - fetch_shapes][k];
}

static int place_all(void)
{
    const struct fetch_shape *plain = shape("alias_plain");
    int at;

    for (unsigned tries = 0;; tries++) {
        unsigned first = rnd(POOL_PAGES), ok = !used[first];

        for (unsigned k = 0; k < ALIASES; k++)
            ok = ok && first + (1U << k) < POOL_PAGES && !used[first + (1U << k)];
        if (ok) {
            place[shape("alias_branch") - fetch_shapes][0] = first;
            if (put(first, shape("alias_branch")->image, 1))
                return -1;
            for (unsigned k = 0; k < ALIASES; k++) {
                alias[k] = first + (1U << k);
                if (put(alias[k], plain->image, 1))
                    return -1;
            }
            break;
        }
        if (tries == 10000)
            return -1;
    }
    for (const struct fetch_shape *s = fetch_shapes; s < fetch_shapes_end; s++) {
        if (!strncmp(s->name, "alias", 5))
            continue;
        for (unsigned k = 0; k < PLACES; k++) {
            unsigned tries = 0;

            do
                at = pick();
            while (at >= 0 && put((unsigned) at, s->image, (unsigned) s->pages) &&
                   ++tries < 1000);
            if (at < 0 || tries == 1000)
                return -1;
            place[s - fetch_shapes][k] = (unsigned) at;
        }
    }
    at = pick();
    if (at < 0)
        return -1;
    engine_page = (unsigned) at;
    memcpy(line(engine_page, 0), fetch_engine,
           (size_t) (fetch_engine_end - fetch_engine));
    used[engine_page] = 1;
    return 0;
}

/* Does every page that a test evicts lines of still have its evictors? */
static int all_evictable(void)
{
    unsigned list[MATES];

    for (unsigned i = 0; i < POOL_PAGES; i++)
        if (used[i] == 1 && i != engine_page && evictors(i, list, EVICT) < EVICT)
            return 0;
    return 1;
}

static int pool_setup(void)
{
    size_t bytes = POOL_PAGES * FP_PAGE;
    int rc;

    /* The C906 predicts the lower 24 bits of a return address and takes the rest
     * from the pc, so all code is in one such block.
     */
    for (int tries = 0;; tries++) {
        pool = map(bytes);
        if (!pool)
            return 1;
        if (((uintptr_t) pool ^ ((uintptr_t) pool + bytes - 1)) >> 24 == 0)
            break;
        if (tries == 8) {
            printf("fetch-probe: FAIL no pool within 16 MiB\n");
            return 1;
        }
    }
    data = map(DATA_PAGES * STRIDE);
    if (!data)
        return 1;
    for (unsigned i = 0; i < POOL_PAGES; i++)
        if ((rc = physical(line(i, 0), &pool_pa[i])))
            return rc;
    for (colours = 16;; colours = 4) {
        memset(used, 0, sizeof used);
        for (uintptr_t a = (uintptr_t) pool, e = a + bytes; a < e;
             a = (a & ~(MEGA - 1)) + MEGA)
            used[(a - (uintptr_t) pool) / FP_PAGE] = 2;
        for (size_t o = 0; o < bytes; o += FP_LINE)
            memcpy(pool + o, fetch_slot, FP_LINE);
        if (!place_all() && all_evictable())
            break;
        if (colours == 4) {
            printf("fetch-probe: UNSUPPORTED too few pages that share a set\n");
            return 3;
        }
    }
    if (mprotect(pool, bytes, PROT_READ | PROT_EXEC) || split(pool, bytes) ||
        split(data, DATA_PAGES * STRIDE)) {
        printf("fetch-probe: FAIL mprotect: %s\n", strerror(errno));
        return 1;
    }
    __asm__ volatile("fence.i" ::: "memory");
    engine = (fetch_engine_fn *) (uintptr_t) line(engine_page, 0);
    op_wait = (uintptr_t) line(engine_page, 0) + (size_t) (fetch_wait - fetch_engine);
    op_load = (uintptr_t) line(engine_page, 0) + (size_t) (fetch_load - fetch_engine);
    op_store =
        (uintptr_t) line(engine_page, 0) + (size_t) (fetch_store - fetch_engine);
    return 0;
}

/* ---- building and running a sequence */

static void op(uintptr_t target, uint64_t a4, uint64_t a5, uint64_t a6, uint64_t a7)
{
    ops[n_ops++] = (struct fetch_op) {target, a4, a5, a6, a7};
}

static void go(const unsigned char *target, uint64_t a5)
{
    op((uintptr_t) target, 0, a5, 0, 0);
}

static void settle(void)
{
    op(op_wait, 0, FP_SETTLE, 0, 0);
}

static void probe(const unsigned char *target)
{
    probes[n_probes++] = n_ops;
    go(target, 0);
}

/* Lines first to last of a page leave the cache. With shift the same jumps go to
 * other lines, which leaves these alone and the branch history the same.
 */
static void evict(unsigned page, unsigned first, unsigned last, unsigned shift)
{
    unsigned list[EVICT], n = evictors(page, list, EVICT);

    for (unsigned l = first; l <= last; l++)
        for (unsigned i = 0; i < n; i++)
            go(line(list[i], l + shift), 0);
}

static void begin(void)
{
    n_ops = n_probes = action = 0;
}

static uint64_t run(void)
{
    uint64_t got = 0;

    engine(ops, res, n_ops, &got);
    return got;
}

/* A test: build() makes the sequence of one sample, of the same length in
 * instructions each time, and returns the page that the row names.
 */
struct test {
    const char *name;
    unsigned (*build)(const struct test *, unsigned i);
    const char *shape;
    unsigned arg;
};

/* The instructions of an undisturbed run: the fewest of 32. */
static int undisturbed(const struct test *t, uint64_t *want)
{
    *want = UINT64_MAX;
    for (unsigned i = 0; i < 32; i++) {
        uint64_t got;

        begin();
        (void) t->build(t, i);
        got = run();
        if (got < *want)
            *want = got;
    }
    if (!instret || *want >= n_ops)
        return 0;
    printf("fetch-probe: UNSUPPORTED instret does not count\n");
    return 3;
}

static int sample(const struct test *t)
{
    unsigned kept = 0, taken = 0;
    uint64_t want;
    int rc = undisturbed(t, &want);

    if (rc)
        return rc;
    while (kept < reps) {
        const struct fetch_res *a = &res[0];
        unsigned at;
        size_t n;

        if (taken++ == 8 * reps + 100) {
            printf("fetch-probe: FAIL %s: of %u samples %u count\n", t->name, taken,
                   kept);
            return 1;
        }
        begin();
        at = t->build(t, taken);
        if (run() != want && instret)
            continue;
        kept++;
        a += action;
        n = (size_t) snprintf(text + text_used, 200,
                              "fetch-probe: row test=%s at=%x a=%u,%u,%u,%u,%u p=",
                              t->name, at * FP_PAGE, a->cycles, a->imiss, a->dmiss,
                              a->x, a->y);
        for (unsigned i = 0; i < n_probes; i++)
            n += (size_t) snprintf(text + text_used + n, 24, "%s%u:%u",
                                   i ? "," : "", res[probes[i]].cycles,
                                   res[probes[i]].imiss);
        text[text_used + n++] = '\n';
        if (row_done(n))
            return 1;
    }
    if (flush())
        return 1;
    printf("fetch-probe: stat test=%s kept=%u disturbed=%u\n", t->name, kept,
           taken - kept);
    return 0;
}

/* ---- tests without a shape */

static unsigned free_page(void)
{
    int i = pick();

    return i < 0 ? 0 : (unsigned) i; /* all_evictable() has seen to it */
}

static unsigned free_line(void)
{
    return FP_FREE + rnd(64 - FP_FREE);
}

/* arg 1: jump to the line in between. */
static unsigned t_slot(const struct test *t, unsigned i)
{
    unsigned p = free_page(), l = free_line();

    (void) i;
    evict(p, l, l, 0);
    action = n_ops;
    if (t->arg)
        go(line(p, l), 0);
    else
        settle();
    settle();
    probe(line(p, l));
    return p;
}

/* Jump into the second half of line l, which is even or, with arg 1, odd. Is its
 * first half there, and the next line?
 */
static unsigned t_half(const struct test *t, unsigned i)
{
    unsigned p = free_page(), l = FP_FREE + 2 * rnd((62 - FP_FREE) / 2) + t->arg;

    (void) i;
    evict(p, l, l + 1, 0);
    action = n_ops;
    go(line(p, l) + FP_LINE / 2, 0);
    settle();
    probe(line(p, l));
    probe(line(p, l + 1));
    return p;
}

/* A load of the line itself. */
static unsigned t_data_line(const struct test *t, unsigned i)
{
    unsigned p = free_page(), l = free_line();

    (void) t;
    (void) i;
    evict(p, l, l, 0);
    action = n_ops;
    op(op_load, FP_LINE / 2, (uintptr_t) line(p, l), 2, 0);
    settle();
    probe(line(p, l));
    return p;
}

/* Four resident lines, then a sweep: loads that miss the D-cache and the TLBs in
 * each step or, with arg 1, stores to 128 KiB.
 */
static unsigned t_sweep(const struct test *t, unsigned i)
{
    unsigned p = free_page();
    const unsigned at[4] = {FP_FREE + rnd(4), FP_FREE + 4 + rnd(4),
                            FP_FREE + 8 + rnd(4), FP_FREE + 12 + rnd(4)};

    (void) i;
    for (int k = 0; k < 4; k++) {
        evict(p, at[k], at[k], 0);
        go(line(p, at[k]), 0);
    }
    action = n_ops;
    if (t->arg)
        op(op_store, FP_LINE, (uintptr_t) dirty, SWEEP, 0);
    else
        op(op_load, STRIDE, (uintptr_t) data, SWEEP, 0);
    settle();
    for (int k = 0; k < 4; k++)
        probe(line(p, at[k]));
    return p;
}

/* Random jumps to n lines of one set, behind EVICT others that set its state. */
static int traces(unsigned n)
{
    for (unsigned k = 0; k < reps;) {
        unsigned p = free_page(), l = free_line(), list[MATES], who[TRACE];
        uint64_t want = 0;
        size_t u;
        int again = 0;

        (void) evictors(p, list, MATES);
        begin();
        for (unsigned i = 0; i < EVICT; i++)
            go(line(list[n + i], l), 0);
        for (unsigned i = 0; i < TRACE; i++) {
            who[i] = rnd(n);
            go(line(list[who[i]], l), 0);
        }
        /* Every step is the same instructions, so a second run tells. */
        for (int i = 0; i < 8; i++) {
            uint64_t got = run();

            if (instret && got != want) {
                again = 1;
                want = got < want || !want ? got : want;
                continue;
            }
            again = 0;
            break;
        }
        if (again)
            continue;
        u = (size_t) snprintf(text + text_used, 100,
                              "fetch-probe: trace lines=%u at=%x seq=", n,
                              p * FP_PAGE + l * FP_LINE);
        for (unsigned i = 0; i < TRACE; i++)
            text[text_used + u++] = (char) ('0' + who[i]);
        u += (size_t) snprintf(text + text_used + u, 10, " miss=");
        for (unsigned i = 0; i < TRACE; i++)
            text[text_used + u++] = res[EVICT + i].imiss ? '1' : '0';
        text[text_used + u++] = '\n';
        if (row_done(u))
            return 1;
        k++;
    }
    return flush();
}

/* ---- wrong ways */

static void probe_down(unsigned page, unsigned last, unsigned first)
{
    for (unsigned l = last + 1; l-- > first;)
        probe(line(page, l));
}

/* The branch is taken TRAIN times, and then it is not. arg 1: the wrong way is in
 * the cache already, for the times of the right way.
 */
static unsigned t_taken(const struct test *t, unsigned i)
{
    unsigned p = where(t->shape, i % PLACES), last = FP_SLED + FP_DEPTH - 1;

    go(line(p, FP_ENTRY), 0); /* the right way is warm from here on */
    for (unsigned k = 0; k < TRAIN; k++) {
        evict(p, FP_SLED, last, 0);
        go(line(p, FP_ENTRY), 1);
    }
    evict(p, FP_SLED, last, t->arg ? FP_FREE - FP_SLED : 0);
    action = n_ops;
    go(line(p, FP_ENTRY), 0);
    settle();
    probe_down(p, last, FP_SLED);
    return p;
}

/* What is behind the branch is the wrong way. arg 0: a branch, trained; 1: a jump
 * or a return, which needs no training; 2: a jump to a register, trained to go to
 * the last word of a line.
 */
static unsigned t_behind(const struct test *t, unsigned i)
{
    unsigned p = where(t->shape, i % PLACES), last = FP_SLED + FP_DEPTH - 1;
    uint64_t right = (uintptr_t) line(p, FP_RIGHT),
             old = (uintptr_t) line(p, FP_OLD) + FP_LINE - 4;

    go(line(p, FP_ENTRY), t->arg ? right : 1);
    for (unsigned k = 0; t->arg != 1 && k < TRAIN; k++) {
        evict(p, FP_SLED + 1, last, 0);
        go(line(p, FP_ENTRY), t->arg ? old : 0);
    }
    if (t->arg == 2)
        evict(p, FP_OLD, FP_OLD + FP_DEPTH - 1, 0);
    evict(p, FP_SLED + 1, last, 0);
    action = n_ops;
    go(line(p, FP_ENTRY), t->arg ? right : 1);
    settle();
    probe_down(p, last, FP_SLED + 1);
    if (t->arg == 2)
        probe_down(p, FP_OLD + FP_DEPTH - 1, FP_OLD);
    return p;
}

/* Straight code runs at the address of a branch, but for the upper bits, that was
 * taken before. First the lines where the branch would go from here, then those
 * where it went.
 */
static unsigned t_alias(const struct test *t, unsigned i)
{
    unsigned b = where("alias_branch", 0), p = alias[t->arg],
             last = FP_OLD + FP_DEPTH - 1;

    (void) i;
    evict(p, FP_OLD, last, 0);
    go(line(p, FP_SLED), 0);
    for (unsigned k = 0; k < TRAIN; k++)
        go(line(b, FP_SLED), 0);
    evict(b, FP_OLD, last, 0);
    action = n_ops;
    go(line(p, FP_SLED), 0);
    settle();
    probe_down(p, last, FP_OLD);
    probe_down(b, last, FP_OLD);
    return p;
}

/* ---- translations */

static void timed(const unsigned char *entry, unsigned n, uint64_t landing)
{
    op((uintptr_t) entry, STRIDE,
       (uintptr_t) data + (n < SWEEP ? rnd(SWEEP - n) * STRIDE : 0), n, landing);
}

/* A jump within the page, after arg loads in other pages. With the top bit of arg
 * it goes to another page, whose translation is gone.
 */
#define OTHER_PAGE 0x80000000U
static unsigned t_itlb(const struct test *t, unsigned i)
{
    unsigned p = where("itlb", i % PLACES), n = t->arg & ~OTHER_PAGE,
             q = t->arg & OTHER_PAGE ? where("itlb", (i + 1) % PLACES) : p;
    uint64_t landing = (uintptr_t) line(q, FP_LANDING);

    timed(line(p, FP_ENTRY), 0, landing);
    timed(line(p, FP_ENTRY), 0, landing);
    action = n_ops;
    timed(line(p, FP_ENTRY), n, landing);
    return p;
}

static unsigned t_itlb_wrong(const struct test *t, unsigned i)
{
    unsigned p = where("itlb_wrong", i % PLACES);
    uint64_t landing = (uintptr_t) line(p, FP_LANDING);

    timed(line(p, FP_WRONG_ENTRY), 64, landing);
    for (unsigned k = 0; k < TRAIN; k++)
        timed(line(p, FP_WRONG_ENTRY), 64, landing | 1);
    action = n_ops;
    timed(line(p, FP_WRONG_ENTRY), t->arg, landing);
    return p;
}

static const struct test tests[] = {
    {"cold", t_slot, NULL, 0},
    {"warm", t_slot, NULL, 1},
    {"half_even", t_half, NULL, 0},
    {"half_odd", t_half, NULL, 1},
    {"data_line", t_data_line, NULL, 0},
    {"load_sweep", t_sweep, NULL, 0},
    {"store_sweep", t_sweep, NULL, 1},
    {"taken_0", t_taken, "taken_0", 0},
    {"taken_0_hot", t_taken, "taken_0", 1},
    {"taken_60", t_taken, "taken_60", 0},
    {"taken_60_hot", t_taken, "taken_60", 1},
    {"taken_0_late", t_taken, "taken_0_late", 0},
    {"taken_60_late", t_taken, "taken_60_late", 0},
    {"behind_branch", t_behind, "behind_branch", 0},
    {"behind_branch_late", t_behind, "behind_branch_late", 0},
    {"behind_jump", t_behind, "behind_jump", 1},
    {"behind_jr", t_behind, "behind_jr", 2},
    {"behind_jr_late", t_behind, "behind_jr_late", 2},
    {"return_60", t_behind, "return_60", 1},
    {"return_60_late", t_behind, "return_60_late", 1},
    {"alias_4k", t_alias, NULL, 0},
    {"alias_8k", t_alias, NULL, 1},
    {"alias_16k", t_alias, NULL, 2},
    {"alias_32k", t_alias, NULL, 3},
    {"alias_64k", t_alias, NULL, 4},
    {"alias_128k", t_alias, NULL, 5},
    {"alias_256k", t_alias, NULL, 6},
    {"alias_512k", t_alias, NULL, 7},
    {"alias_1m", t_alias, NULL, 8},
    {"itlb_0", t_itlb, NULL, 0},
    {"itlb_1", t_itlb, NULL, 1},
    {"itlb_16", t_itlb, NULL, 16},
    {"itlb_2048", t_itlb, NULL, SWEEP},
    {"itlb_other", t_itlb, NULL, SWEEP | OTHER_PAGE},
    {"itlb_wrong_64", t_itlb_wrong, NULL, 64},
    {"itlb_wrong_2048", t_itlb_wrong, NULL, SWEEP},
};

/* ---- time, LR/SC and machine mode */

#define CSR_READS 20000
#define CSR_BATCH 100
static uint32_t spans[CSR_READS];

static int by_value(const void *a, const void *b)
{
    uint32_t x = *(const uint32_t *) a, y = *(const uint32_t *) b;

    return (x > y) - (x < y);
}

/* A run of pairs that no interrupt hit has no failed SC. cold: one pair each, on
 * a line that is not in the cache.
 */
static void lrsc(int cold)
{
    static long (*const count[])(uint64_t *, long, uint64_t *) = {calib_count_d,
                                                                 calib_count_w};
    static uint64_t cell[8] __attribute__((aligned(FP_LINE)));
    long pairs = cold ? 1 : 50;
    unsigned runs = cold ? 2000 : 20000;

    for (int w = 0; w < 2; w++) {
        unsigned long done = 0, failed = 0, interrupted = 0;

        for (unsigned i = 0; i < runs; i++) {
            uint64_t ran;
            long bad;

            for (size_t o = 0; cold && o < SWEEP * STRIDE; o += STRIDE)
                (void) *(volatile uint64_t *) (data + o);
            bad = count[w](cell, pairs, &ran);
            if (instret && ran != CALIB_LRSC_INSTRET(pairs)) {
                interrupted++;
                continue;
            }
            done += (unsigned long) pairs;
            failed += (unsigned long) bad;
        }
        printf("fetch-probe: lrsc line=%s width=%c pairs=%lu failed=%lu "
               "interrupted_runs=%lu\n",
               cold ? "cold" : "hot", w ? 'w' : 'd', done, failed, interrupted);
    }
}

/* Timer interrupts that the kernel has taken on hart 0; counter-calib says why
 * there is no other source in such a boot.
 */
static int irq_count(uint64_t *out)
{
    static char buf[16384];
    static const char key[] = "timer.0.intr=";
    size_t len = 0;
    ssize_t n;
    const char *p;
    int fd = open("/sys/kstats", O_RDONLY);

    if (fd == -1)
        return -1;
    while (len < sizeof buf - 1 &&
           (n = read(fd, buf + len, sizeof buf - 1 - len)) > 0)
        len += (size_t) n;
    close(fd);
    buf[len] = '\0';
    p = strstr(buf, key);
    if (!p)
        return -1;
    *out = strtoull(p + sizeof key - 1, NULL, 10);
    return 0;
}

/* The probes of cost-calib. A read that traps retires the instructions of the
 * handler, as long as machine mode counts; cycle against time over all reads tells
 * if a mode does not. An interrupt spoils one read, so of the reads of a batch
 * that are not exact all above its number of interrupts are alone.
 */
static int csr_reads(int cls, const char *name)
{
    const struct calib_probe *p = calib_probes;
    unsigned exact = 0, more = 0, alone = 0;
    uint64_t want, a[4] = {0}, cycles = 0, ticks = 0;

    while (p->cls != cls)
        p++;
    want = (uint64_t) ((p->last - p->top) / 4 * 2 + 2 + 2 * p->adjust);
    for (unsigned i = 0; i < CSR_READS; i += CSR_BATCH) {
        uint64_t irq0, irq1, c0, c1, t0, t1;
        unsigned before = exact, spoilt;

        if (irq_count(&irq0))
            return -1;
        __asm__ volatile("rdcycle %0\n\trdtime %1" : "=r"(c0), "=r"(t0));
        for (unsigned k = 0; k < CSR_BATCH; k++) {
            struct calib_raw r;

            p->run(a, &r);
            if (r.instret == want)
                spans[exact++] = rec_span(r.d3);
            else
                more += r.instret > want;
        }
        __asm__ volatile("rdcycle %0\n\trdtime %1" : "=r"(c1), "=r"(t1));
        if (irq_count(&irq1))
            return -1;
        cycles += c1 - c0;
        ticks += t1 - t0;
        spoilt = CSR_BATCH - (exact - before);
        if (spoilt > irq1 - irq0)
            alone += spoilt - (unsigned) (irq1 - irq0);
    }
    qsort(spans, exact, sizeof spans[0], by_value);
    printf("fetch-probe: csr name=%s reads=%d exact=%u more=%u less=%u alone=%u "
           "cycle=%llu time=%llu min=%u median=%u max=%u\n",
           name, CSR_READS, exact, more, CSR_READS - exact - more, alone,
           (unsigned long long) cycles, (unsigned long long) ticks,
           exact ? spans[0] : 0, exact ? spans[exact / 2] : 0,
           exact ? spans[exact - 1] : 0);
    return 0;
}

/* Windows of a loop that nothing but the loop may run in. More instructions and
 * no interrupt of the kernel: machine mode ran by itself.
 */
static int windows(unsigned n, uint64_t turns)
{
    unsigned clean = 0, timer = 0, alone = 0;
    uint64_t least = UINT64_MAX, cycles = 0;

    for (unsigned i = 0; i < 32; i++) {
        struct counter_raw r;

        counter_loop(turns, &r);
        if (r.instret < least)
            least = r.instret;
    }
    for (unsigned i = 0; i < n; i++) {
        struct counter_raw r;
        uint64_t irq0, irq1;

        if (irq_count(&irq0))
            break;
        counter_loop(turns, &r);
        if (irq_count(&irq1))
            break;
        cycles += r.cycle;
        if (r.instret == least) {
            clean++;
            continue;
        }
        if (irq1 != irq0) {
            timer++;
            continue;
        }
        if (alone++ < 20)
            printf("fetch-probe: alone window=%u more=%llu cycle=%llu\n", i,
                   (unsigned long long) (r.instret - least),
                   (unsigned long long) r.cycle);
    }
    if (clean + timer + alone != n) {
        printf("fetch-probe: FAIL no timer.0.intr in /sys/kstats\n");
        return 1;
    }
    printf("fetch-probe: window turns=%llu overhead=%lld windows=%u clean=%u "
           "timer=%u alone=%u cycle=%llu\n",
           (unsigned long long) turns,
           (long long) least - 2 * (long long) turns, n, clean, timer, alone,
           (unsigned long long) cycles);
    return 0;
}

static void print_pages(void)
{
    for (unsigned i = 0, k; i < POOL_PAGES; i += k) {
        for (k = 1; i + k < POOL_PAGES && pool_pa[i + k] == pool_pa[i] + k * FP_PAGE;
             k++)
            ;
        printf("fetch-probe: pages va=%lx pa=%llx count=%u\n",
               (unsigned long) line(i, 0), (unsigned long long) pool_pa[i], k);
    }
}

int main(int argc, char **argv)
{
    struct _cost_calib quiet = {.op = _COST_CALIB_STAMP_ARM,
                                .value = _COST_CALIB_STAMP_QUIET};
    unsigned n_windows = 10000;
    int rc;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--no-hpm"))
            hpm = 0;
        else if (!strcmp(argv[i], "--no-instret"))
            instret = 0;
        else if (!strncmp(argv[i], "--only=", 7))
            only = argv[i] + 7;
        else if (!rec_option(argv[i], "--reps=", &reps) &&
                 !rec_option(argv[i], "--windows=", &n_windows)) {
            printf("fetch-probe: unknown argument %s\n", argv[i]);
            return 2;
        }
    }
    if (rec_priority(60))
        return 1;
    /* The 1 s report of an instrumented kernel would fall into our lines. */
    (void) thread_ctl(RTMUX_TCTL_COST_CALIB, &quiet);
    if ((rc = pool_setup()))
        return rc;
    printf("fetch-probe: run reps=%u hpm=%d instret=%d colours=%u only=%s\n", reps,
           hpm, instret, colours, only ? only : "-");
    print_pages();
    /* What needs no cache comes first, so a short log has it. */
    if (!only) {
        if (csr_reads(CALIB_CSR_CYCLE, "cycle") ||
            csr_reads(CALIB_CSR_TIME, "time")) {
            printf("fetch-probe: FAIL no timer.0.intr in /sys/kstats\n");
            return 1;
        }
        lrsc(0);
        lrsc(1);
        if (windows(n_windows, 50000))
            return 1;
    }
    for (size_t i = 0; i < sizeof tests / sizeof tests[0]; i++)
        if ((!only || !strcmp(only, tests[i].name)) && (rc = sample(&tests[i])))
            return rc;
    for (unsigned n = 2; n <= MATES - EVICT; n++)
        if ((!only || !strcmp(only, "trace")) && traces(n))
            return 1;
    printf("fetch-probe: end rows=%u crc=%08x\n", total_rows, ~crc);
    return 0;
}
