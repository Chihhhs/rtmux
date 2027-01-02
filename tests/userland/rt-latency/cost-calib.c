/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* cost-calib - what single operations cost on the C906 (task K, user part).
 *
 *   cost-calib [--samples=34000] [--load] [--depth=256]
 *              [--in= --out= --base= --irq=] [--no-hpm] [--no-instret] [--rtc]
 *
 * Needs an instrumented kernel (physical addresses) and rtmux.cycles=1
 * rtmux.hpm=1, and for its figures to fit the bounds rtmux.noprefetch=1. For
 * each class it prints
 *
 *   cost-calib: variant class=<c> id=<n> name=<what>
 *   cost-calib: stat class=<c> kept=<n> trapped=<n> miscounted=<n> other=<n>
 *   CALIB class=<c> kind=... includes=... base=... sample=... per=...
 *
 * and the records, metric CALIB, that scripts/wcet/calibrate.py reads: d1 the
 * empty bracket, d3 the whole one, d2 the variant, d2b the cache misses that the
 * hardware counted in d3 (only miss, wb and walk). docs/wcet/cost-calib.md says
 * what each class is. What U-mode cannot time is listed as missing.
 *
 * A sample counts only if instret grew by exactly the instructions written. While
 * every mode counts, none with an interrupt or a trap in it does. That says nothing
 * of what delays the hart without an instruction. A rejected sample is taken again.
 *
 * --no-hpm (no check of the cache misses), --no-instret and --rtc (the clock of
 * QEMU virt in place of the GPIO) are for QEMU, whose timings mean nothing. With
 * any of them the class lines say UNVERIFIED, which calibrate.py refuses. Exit
 * status: 0 done, 1 failed, 3 not possible on this machine or kernel.
 */

#include <fcntl.h>
#include <spawn.h>
#include <sys/wait.h>
#include <time.h>

#include "cost-calib.h"
#include "irq-source.h"
#include "rt-record.h"

#define PAGE 4096
#define MEGA (2UL * 1024 * 1024)
#define CALL_INSTRET 100 /* the trap entry alone stores 31 registers */
#define BATCH 64         /* timed steps of one call of a chase */
#define FLUSH 4096       /* untimed ones before: 4 times the lines of 64 KiB */
#define SWEEP_LINES 2048 /* 128 KiB, twice the D-cache */
#define WALK_PAGES 2048U
#define CODE_PAGES 32U
#define TARGETS (62U * CODE_PAGES) /* without the primer and the line after it */
/* Lines of a page that the chase leaves out. calib_chase_* writes its results to
 * the same lines of another page, so into cache sets that the chase never uses.
 */
#define SCRATCH_LINES 16U
#define CHASE_LINES ((unsigned) (MEGA / PAGE) * (64U - SCRATCH_LINES))

enum { CLS_GPIO = CALIB_MMIO_READ, CLS_MISS, CLS_WB, CLS_WALK, CLS_COUNT };

static const struct {
    const char *name, *rule;
} classes[CLS_COUNT] = {
#define BLOCK_RULE "kind=total includes=- base=- sample=block per=1000"
#define SINGLE_RULE "kind=total includes=- base=- sample=single per=1"
    [CALIB_ALU] = {"alu", BLOCK_RULE},
    [CALIB_LOAD] = {"load", BLOCK_RULE},
    [CALIB_STORE] = {"store", BLOCK_RULE},
    [CALIB_MUL] = {"mul", BLOCK_RULE},
    [CALIB_DIV] = {"div", BLOCK_RULE},
    [CALIB_AMO] = {"amo", BLOCK_RULE},
    [CALIB_LRSC] = {"lrsc", BLOCK_RULE},
    /* Not "fence": ipath.py would take that for sfence.vma, too. */
    [CALIB_FENCE_BLOCK] = {"fence-block", BLOCK_RULE},
    [CALIB_FENCE] = {"fence:fence", SINGLE_RULE},
    [CALIB_BRANCH] = {"branch", SINGLE_RULE},
    [CALIB_CSR_CYCLE] = {"csr:cycle", SINGLE_RULE},
    [CALIB_CSR_TIME] = {"csr:time", SINGLE_RULE},
    [CALIB_CSR_FCSR] = {"csr:fcsr", SINGLE_RULE},
    [CLS_GPIO] = {"mmio:gpio", SINGLE_RULE},
    [CLS_MISS] = {"miss",
                  "kind=increment includes=- base=load sample=single per=1"},
    [CLS_WB] = {"wb", "kind=increment includes=- base=miss sample=single per=1"},
    [CLS_WALK] = {"walk",
                  "kind=increment includes=- base=miss sample=single per=1"},
};

/* Classes of docs/wcet/calibration.md that need S-mode or a stamp in it. The
 * kernel already times C_hw, for gpio-loopback --poll.
 */
static const char *const kernel_classes[] = {
    "fence:sfence.vma", "csr:satp",          "csr:scause",
    "csr:sepc",         "csr:sie",           "csr:sscratch",
    "csr:sstatus",      "sbi",               "mtrap",
    "mmio:plic-claim",  "mmio:plic-complete", "mmio:plic-enable",
    "mmio:plic-priority", "mmio:plic-threshold", "ecall",
    "sret",             "trap_entry",
};

static int hpm = 1, instret = 1, load;
static unsigned samples = 34000; /* three boots make the 100,000 of a class */
static struct rt_record *rec;
static uint64_t rng = 20261217;
static struct irq_source gpio; /* base, or rtc */

static struct {
    unsigned taken, kept, trapped, miscounted, other, pause;
} st;

static uint64_t rnd64(void)
{
    rng ^= rng >> 12;
    rng ^= rng << 25;
    rng ^= rng >> 27;
    return rng * 0x2545f4914f6cdd1dULL;
}

static unsigned rnd(unsigned n)
{
    return (unsigned) (rnd64() >> 32) % n;
}

static void shuffle(uint32_t *a, unsigned n)
{
    for (unsigned i = n - 1; i > 0; i--) {
        unsigned j = rnd(i + 1);
        uint32_t t = a[i];

        a[i] = a[j];
        a[j] = t;
    }
}

/* A counter that U-mode may not read kills the process, so a child tries them. */
static int counters_readable(char *self_path)
{
    char *child[] = {self_path, "--read-counters", NULL};
    pid_t pid;
    int status;

    if (posix_spawn(&pid, self_path, NULL, NULL, child, NULL) != 0 ||
        waitpid(pid, &status, 0) != pid) {
        printf("cost-calib: FAIL no child process\n");
        return 1;
    }
    if (WIFEXITED(status) && WEXITSTATUS(status) == 0)
        return 0;
    printf("cost-calib: UNSUPPORTED a counter is not readable in U-mode "
           "(rtmux.cycles=1 rtmux.hpm=1)\n");
    return 3;
}

static int read_counters(void)
{
    uint64_t v = rec_cycle() + rec_instret();

    __asm__ volatile("csrr %0, hpmcounter3\n csrr %0, hpmcounter4" : "+r"(v));
    return 0;
}

static uint64_t instructions(const char *from, const char *to)
{
    return (uint64_t) (to - from) / 4;
}

/* ---- the kept samples of the class at hand */

static void start(void)
{
    struct _cost_calib quiet = {.op = _COST_CALIB_STAMP_ARM,
                                .value = _COST_CALIB_STAMP_QUIET};

    /* The 1 s report of an instrumented kernel would fall into our lines. */
    (void) thread_ctl(RTMUX_TCTL_COST_CALIB, &quiet);
    memset(&st, 0, sizeof st);
}

/* 1 while the class needs more samples, 0 when it has them, -1 to give up. */
static int wanted(int cls)
{
    if (st.kept == samples + REC_WARMUP)
        return 0;
    if (st.taken < 8 * (uint64_t) (samples + REC_WARMUP)) {
        /* This thread never blocks, so L1 would not run without a pause. */
        if (load && st.taken - st.pause >= 256) {
            const struct timespec ms = {.tv_nsec = 1000000};

            st.pause = st.taken;
            (void) nanosleep(&ms, NULL);
        }
        return 1;
    }
    printf("cost-calib: FAIL %s: of %u samples %u count (%u trapped, %u with "
           "another number of cache misses, %u other)\n",
           classes[cls].name, st.taken, st.kept, st.trapped, st.miscounted,
           st.other);
    return -1;
}

static int trapped(uint64_t got, uint64_t want)
{
    if (!instret || got == want)
        return 0;
    st.trapped++;
    return 1;
}

/* A sample with more misses than its operation can have is another operation. */
static int miscounted(uint64_t misses, uint64_t least, uint64_t most)
{
    if (!hpm || (misses >= least && misses <= most))
        return 0;
    st.miscounted++;
    return 1;
}

static void keep(unsigned variant, uint64_t d1, uint64_t d3, uint32_t events)
{
    struct rt_record *r = &rec[st.kept % samples];

    if (st.kept == samples + REC_WARMUP)
        return;
    /* The warm-up goes to the same place and is written over. */
    if (st.kept >= REC_WARMUP) {
        r = &rec[st.kept - REC_WARMUP];
        r->seq = st.kept - REC_WARMUP;
    }
    r->d1 = rec_span(d1);
    r->d2 = variant;
    r->d2b = events;
    r->d3 = rec_span(d3);
    st.kept++;
}

static int finish(int cls)
{
    const char *name = classes[cls].name;

    printf("cost-calib: stat class=%s kept=%u trapped=%u miscounted=%u other=%u\n",
           name, samples, st.trapped, st.miscounted, st.other);
    printf("%s class=%s %s\n", hpm && instret ? "CALIB" : "UNVERIFIED", name,
           classes[cls].rule);
    if (!rec_print("CALIB", name, "cycle", rec, samples, REC_WARMUP))
        return 0;
    printf("cost-calib: FAIL %s: the console did not take the records\n", name);
    return -1;
}

static void variant(int cls, unsigned id, const char *name)
{
    printf("cost-calib: variant class=%s id=%u name=%s\n", classes[cls].name, id,
           name);
}

/* ---- blocks and single instructions */

static unsigned char hot[1024] __attribute__((aligned(CALIB_LINE)));
static uint64_t zero_line[CALIB_LINE / 8] __attribute__((aligned(CALIB_LINE)));
static void *self __attribute__((aligned(CALIB_LINE))) = &self;
static uint64_t cell __attribute__((aligned(CALIB_LINE)));

static uint64_t probe_instret(const struct calib_probe *p)
{
    return (uint64_t) ((int64_t) (2 * instructions(p->top, p->last)) + 2 +
                       2 * p->adjust);
}

static uint64_t any_width(void)
{
    uint64_t v = rnd64() >> rnd(64);

    return rnd(2) ? v : 0 - v;
}

static void probe_args(int cls, unsigned n, uint64_t a[4])
{
    static const uint64_t hard[][2] = {
        {UINT64_MAX, 1}, {INT64_MAX, 1},          {1ULL << 63, UINT64_MAX},
        {INT64_MAX, 3},  {0x8000000000000001, 3}, {UINT32_MAX, 1},
        {INT32_MAX, 3},  {1, INT64_MAX},          {12345, 0},
    };

    a[0] = rnd64() | 1;
    a[1] = rnd64() | 1ULL << 63 | 1;
    a[2] = a[3] = 0;
    switch (cls) {
    case CALIB_LOAD:
        a[0] = (uintptr_t) &self;
        a[1] = (uintptr_t) zero_line;
        break;
    case CALIB_DIV:
        a[0] = any_width();
        a[1] = any_width();
        if (n % 2) {
            memcpy(a, hard[n / 2 % (sizeof hard / sizeof hard[0])],
                   sizeof hard[0]);
        }
        /* About as wide, but another quotient. */
        a[2] = a[0] ^ 2;
        a[3] = a[1] > 3 ? a[1] ^ 1 : a[1];
        break;
    case CALIB_STORE:
    case CALIB_FENCE:
        a[0] = (uintptr_t) hot;
        break;
    case CALIB_AMO:
    case CALIB_LRSC:
        a[0] = (uintptr_t) &cell;
        break;
    default:
        break;
    }
}

/* The variants of a class take turns, and each has to give its share. */
static int probe_class(int cls)
{
    const struct calib_probe *p[40];
    unsigned kept[40] = {0}, n = 0;
    uint64_t a[4];
    int more;

    for (const struct calib_probe *q = calib_probes; q < calib_probes_end; q++)
        if (q->cls == cls && n < sizeof p / sizeof p[0])
            p[n++] = q;
    for (unsigned i = 0; i < n; i++)
        variant(cls, i, p[i]->name);
    start();
    for (; (more = wanted(cls)) > 0; st.taken++) {
        unsigned v = st.taken % n;
        struct calib_raw r;

        probe_args(cls, st.taken / n, a);
        p[v]->run(a, &r);
        if (trapped(r.instret, probe_instret(p[v])))
            continue;
        if (cls == CALIB_LRSC && r.aux && instret) {
            st.other++; /* the last SC failed */
            continue;
        }
        keep(v, r.d1, r.d3, REC_NONE);
        kept[v]++;
    }
    if (more < 0)
        return -1;
    for (unsigned i = 0; i < n; i++) {
        if (kept[i] >= samples / n / 2)
            continue;
        printf("cost-calib: FAIL %s: only %u samples of %s\n", classes[cls].name,
               kept[i], p[i]->name);
        return -1;
    }
    return finish(cls);
}

/* Map the device. Unlike irq_source_open() it sets nothing up and attaches to
 * nothing, so it needs no interrupt privilege. 0, or -1.
 */
static int gpio_open(void)
{
    struct rtmux_resource_handle h;
    int rc = rtmux_delegate_device(
        gpio.rtc ? RTMUX_DEVICE_GOLDFISH_RTC : RTMUX_DEVICE_DW_GPIO, 0x1000,
        gpio.rtc ? RTMUX_DELEGATE_ANY_BASE : gpio.base, &h);

    if (rc != EOK) {
        printf("cost-calib: FAIL mmio:gpio: delegate: %s\n", strerror(rc));
        return -1;
    }
    gpio.dev = mmap(0, 0x1000, PROT_READ | PROT_WRITE | PROT_NOCACHE,
                    MAP_PHYS | MAP_SHARED, NOFD, (off_t) h.base);
    if (gpio.dev != MAP_FAILED)
        return 0;
    printf("cost-calib: FAIL mmio:gpio: mmap: %s\n", strerror(errno));
    return -1;
}

/* The registers that the handler of M2 writes, and two that can be read without
 * an effect. Every write is without one, too: 0 acknowledges no interrupt, and
 * the others get the value that they have.
 */
static int gpio_class(void)
{
    const struct calib_probe *rd = NULL, *wr = NULL;
    const struct {
        const char *name;
        int write;
        unsigned off;
    } regs[2][4] = {
        {{"write_eoi", 1, 0x4c},
         {"write_dr", 1, 0x00},
         {"read_ext_porta", 0, 0x50},
         {"read_dr", 0, 0x00}},
        {{"rtc_write_clear", 1, 0x1c},
         {"rtc_write_irq_enabled", 1, 0x10},
         {"rtc_read_time", 0, 0x00},
         {"rtc_read_irq_enabled", 0, 0x10}},
    };
    unsigned kept[4] = {0};
    uint32_t value[4];
    int more;

    if (!gpio.base && !gpio.rtc) {
        printf("cost-calib: missing class=mmio:gpio owner=user reason=no_pins\n");
        return 0;
    }
    if (gpio_open())
        return -1;
    for (unsigned i = 0; i < 4; i++) {
        unsigned off = regs[gpio.rtc][i].off;

        value[i] = i == 0 ? 0 : SRC_REG(&gpio, off);
    }
    for (const struct calib_probe *q = calib_probes; q < calib_probes_end; q++) {
        if (q->cls == CALIB_MMIO_READ)
            rd = q;
        if (q->cls == CALIB_MMIO_WRITE)
            wr = q;
    }
    for (unsigned i = 0; i < 4; i++)
        variant(CLS_GPIO, i, regs[gpio.rtc][i].name);
    start();
    for (; (more = wanted(CLS_GPIO)) > 0; st.taken++) {
        unsigned v = st.taken % 4, off = regs[gpio.rtc][v].off;
        const struct calib_probe *p = regs[gpio.rtc][v].write ? wr : rd;
        uint64_t a[4] = {(uintptr_t) gpio.dev + off, value[v]};
        struct calib_raw r;

        p->run(a, &r);
        if (trapped(r.instret, probe_instret(p)))
            continue;
        keep(v, r.d1, r.d3, REC_NONE);
        kept[v]++;
    }
    for (unsigned i = 0; more == 0 && i < 4; i++) {
        if (kept[i] < samples / 8) {
            printf("cost-calib: FAIL mmio:gpio: only %u samples of %s\n", kept[i],
                   regs[gpio.rtc][i].name);
            more = -1;
        }
    }
    return more ? -1 : finish(CLS_GPIO);
}

/* ---- caches and TLB */

static unsigned char *mega;      /* 2 MiB of one large page */
static unsigned char *pages;     /* WALK_PAGES of 4 KiB */
static unsigned char *code;      /* CODE_PAGES with a slot in every line */
static void *chain;              /* where the chase of mega goes on */
static uint32_t order[CHASE_LINES], page_order[WALK_PAGES],
    target_order[TARGETS];
static unsigned next_page, next_target;
static struct calib_step steps[2][PAGE / sizeof(struct calib_step)]
    __attribute__((aligned(PAGE)));

/* 0, or the exit status. */
static int physical(const void *va, uint64_t *pa)
{
    struct _cost_calib c = {.op = _COST_CALIB_PHYS,
                            .addr = (uint64_t) (uintptr_t) va};

    if (thread_ctl(RTMUX_TCTL_COST_CALIB, &c) != -1) {
        *pa = c.result;
        return 0;
    }
    if (errno == EINVAL) {
        printf("cost-calib: UNSUPPORTED kernel without CONFIG_INSTRUMENTATION\n");
        return 3;
    }
    printf("cost-calib: FAIL physical address: %s\n", strerror(errno));
    return 1;
}

static void *map(size_t n, int flags)
{
    void *p = mmap(NULL, n, PROT_READ | PROT_WRITE,
                   flags | MAP_PRIVATE | MAP_ANON, NOFD, 0);

    if (p == MAP_FAILED) {
        printf("cost-calib: FAIL mmap of %zu: %s\n", n, strerror(errno));
        return NULL;
    }
    memset(p, 0, n);
    return p;
}

/* Twice the size of contiguous memory holds an aligned 2 MiB, but a large page
 * also needs a virtual address that agrees with the physical one modulo 2 MiB,
 * and mmap() does not choose by that. So map a memory object once to see where it
 * is, and once more at a fitting address. roottask maps with the largest page
 * that fits; the page table itself is not visible from here.
 */
static int mega_setup(void)
{
    int fd = shm_open("/cost-calib", O_RDWR | O_CREAT, 0600), rc;
    unsigned char *p = MAP_FAILED, *hole;
    flock_t size = {.l_whence = SEEK_SET, .l_len = 2 * MEGA};
    uint64_t first, pa;

    if (fd != -1) {
        (void) shm_unlink("/cost-calib");
        if (fcntl(fd, F_ALLOCSP, &size) != -1)
            p = mmap(NULL, 2 * MEGA, PROT_READ | PROT_WRITE,
                     MAP_SHARED, fd, 0);
    }
    if (p == MAP_FAILED) {
        printf("cost-calib: FAIL pool: %s\n", strerror(errno));
        return 1;
    }
    memset(p, 0, 2 * MEGA);
    hole = map(4 * MEGA, 0);
    if (!hole || munmap(hole, 4 * MEGA))
        return 1;
    rc = physical(p, &first);
    if (rc)
        return rc;
    hole = (unsigned char *) (((uintptr_t) hole + MEGA - 1) & ~(MEGA - 1));
    p = mmap(hole + first % MEGA, 2 * MEGA, PROT_READ | PROT_WRITE,
             MAP_SHARED | MAP_FIXED, fd, 0);
    if (p == MAP_FAILED) {
        printf("cost-calib: FAIL pool: %s\n", strerror(errno));
        return 1;
    }
    mega = (unsigned char *) (((uintptr_t) p + MEGA - 1) & ~(MEGA - 1));
    first += (uint64_t) (mega - p);
    for (size_t o = 0; o < MEGA; o += PAGE) {
        if (!physical(mega + o, &pa) && pa == first + o && !(first % MEGA))
            continue;
        printf("cost-calib: UNSUPPORTED no memory for a 2 MiB page\n");
        return 3;
    }
    printf("cost-calib: pool va=%lx pa=%llx bytes=%lu\n", (unsigned long) mega,
           (unsigned long long) first, MEGA);
    for (unsigned i = 0, o = 0; o < MEGA; o += CALIB_LINE)
        if (o % PAGE / CALIB_LINE >= SCRATCH_LINES)
            order[i++] = o;
    shuffle(order, CHASE_LINES);
    for (unsigned i = 0; i < CHASE_LINES; i++)
        *(void **) (mega + order[i]) = mega + order[(i + 1) % CHASE_LINES];
    chain = mega + order[0];
    return 0;
}

static int pages_setup(void)
{
    uintptr_t end;

    pages = map(WALK_PAGES * PAGE, 0);
    code = map(CODE_PAGES * PAGE, 0);
    if (!pages || !code)
        return 1;
    /* A page with other rights in each 2 MiB: no large page can map them. */
    end = (uintptr_t) pages + WALK_PAGES * PAGE;
    for (uintptr_t at = (uintptr_t) pages; at < end; at = (at & ~(MEGA - 1)) + MEGA)
        if (mprotect((void *) at, PAGE, PROT_READ))
            goto fail;
    for (unsigned o = 0; o < CODE_PAGES * PAGE; o += CALIB_LINE)
        memcpy(code + o, calib_slot, CALIB_LINE);
    if (mprotect(code, CODE_PAGES * PAGE, PROT_READ | PROT_EXEC))
        goto fail;
    __asm__ volatile("fence.i" ::: "memory");
    for (unsigned i = 0; i < WALK_PAGES; i++)
        page_order[i] = i;
    shuffle(page_order, WALK_PAGES);
    for (unsigned i = 0; i < TARGETS; i++)
        target_order[i] = (i / 62 * 64 + 2 + i % 62) * CALIB_LINE;
    shuffle(target_order, TARGETS);
    return 0;
fail:
    printf("cost-calib: FAIL mprotect: %s\n", strerror(errno));
    return 1;
}

static void chase(int dirty)
{
    chain = (dirty ? calib_chase_dirty : calib_chase_clean)(chain, steps[dirty],
                                                            BATCH, FLUSH);
}

static uint64_t chase_instret(int dirty)
{
    return 2 + 2 * (dirty ? instructions(calib_chase_dirty_top,
                                         calib_chase_dirty_last)
                          : instructions(calib_chase_clean_top,
                                         calib_chase_clean_last));
}

static struct calib_fetch_raw fetch(void)
{
    struct calib_fetch_raw r;
    uint32_t o = target_order[next_target++ % TARGETS];

    calib_fetch(code + o / PAGE * PAGE, code + o, &r);
    return r;
}

/* Data lines and lines of code take turns: miss stands for both. */
static int miss_class(void)
{
    /* rdcycle and jr of each of the three slots are not between the labels. */
    uint64_t want_fetch =
        2 + 3 * (instructions(calib_fetch_top, calib_fetch_last) + 2);
    int more;

    variant(CLS_MISS, 0, "data_read_clean_victim");
    variant(CLS_MISS, 1, "fetch");
    start();
    while ((more = wanted(CLS_MISS)) > 0) {
        unsigned got = 0;

        chase(0);
        for (unsigned i = 0; i < BATCH; i++) {
            const struct calib_step *s = &steps[0][i];

            st.taken++;
            if (trapped(s->instret, chase_instret(0)) || miscounted(s->event, 1, 1))
                continue;
            keep(0, s->hit, s->miss, s->event);
            got++;
        }
        while (got) {
            struct calib_fetch_raw r = fetch();

            if (wanted(CLS_MISS) <= 0)
                break;
            st.taken++;
            /* The jump back can miss, too, behind the end stamp. */
            if (trapped(r.instret, want_fetch) ||
                miscounted(r.event, 1, UINT64_MAX))
                continue;
            keep(1, r.warm, r.cold, (uint32_t) r.event);
            got--;
        }
    }
    return more ? -1 : finish(CLS_MISS);
}

/* d1 is a miss with a clean victim, d3 one with a dirty victim. */
static int wb_class(void)
{
    int more;

    variant(CLS_WB, 0, "data_read_dirty_victim");
    start();
    while ((more = wanted(CLS_WB)) > 0) {
        chase(0);
        chase(1);
        for (unsigned i = 0; i < BATCH; i++) {
            const struct calib_step *c = &steps[0][i], *d = &steps[1][i];

            st.taken++;
            if (trapped(c->instret, chase_instret(0)) ||
                trapped(d->instret, chase_instret(1)) ||
                miscounted(c->event, 1, 1) || miscounted(d->event, 1, 1))
                continue;
            keep(0, c->miss, d->miss, d->event);
        }
    }
    return more ? -1 : finish(CLS_WB);
}

/* d3 is a load that misses the TLB and the cache, d1 the next one in the page,
 * which misses the cache only. The walker may load its entries through the
 * D-cache, and ipath.py charges one wb for the access and none for those, so the
 * variant with modified lines all over the cache has to be part of walk.
 */
static int walk_class(void)
{
    /* Seven instructions of the function run once: four before the first pass
     * and three between the two. The dirty one has one more in the sweep.
     */
    uint64_t want[2] = {
        2 * instructions(calib_walk_clean_start, calib_walk_clean_end) - 7 +
            4 * (SWEEP_LINES - 1),
        2 * instructions(calib_walk_dirty_start, calib_walk_dirty_end) - 7 +
            5 * (SWEEP_LINES - 1)};
    unsigned full = 0, part = 0, none = 0, kept[2] = {0};
    int more;

    variant(CLS_WALK, 0, "data_read_clean_victims");
    variant(CLS_WALK, 1, "data_read_dirty_victims");
    start();
    for (; (more = wanted(CLS_WALK)) > 0; st.taken++) {
        unsigned char *page =
            pages + (size_t) page_order[next_page++ % WALK_PAGES] * PAGE;
        unsigned v = kept[1] < kept[0];
        struct calib_walk_raw r;

        (v ? calib_walk_dirty : calib_walk_clean)(
            mega, page + rnd(CALIB_Y / CALIB_LINE) * CALIB_LINE, &r, SWEEP_LINES);
        /* One miss is that of the data, and Sv39 has three levels. */
        if (trapped(r.instret, want[v]) || miscounted(r.walk_event, 1, 4) ||
            miscounted(r.miss_event, 1, 1))
            continue;
        if (r.walk_event == 4)
            full++;
        else if (r.walk_event > 1)
            part++;
        else
            none++;
        keep(v, r.miss, r.walk, (uint32_t) r.walk_event);
        kept[v]++;
    }
    if (more)
        return -1;
    printf("cost-calib: walk three_misses=%u fewer=%u none=%u verdict=%s\n", full,
           part, none,
           !hpm             ? "unverified"
           : !part && !none ? "cached_walk_all_missed"
           /* Or there was no walk: the walker's misses are the only sign of it. */
           : !part && !full ? "no_walk_miss_seen"
                            : "mixed");
    return finish(CLS_WALK);
}

/* ---- evidence beside the costs */

static void lrsc_evidence(void)
{
    static long (*const count[])(uint64_t *, long, uint64_t *) = {calib_count_d,
                                                                 calib_count_w};
    for (int w = 0; w < 2; w++) {
        unsigned long pairs = 0, failed = 0, interrupted = 0;

        for (int i = 0; i < 20000; i++) {
            uint64_t ran;
            long bad = count[w](&cell, 50, &ran);

            if (instret && ran != CALIB_LRSC_INSTRET(50)) {
                interrupted++;
                continue;
            }
            pairs += 50;
            failed += (unsigned long) bad;
        }
        printf("cost-calib: lrsc width=%c pairs=%lu failed=%lu "
               "interrupted_runs=%lu\n",
               w ? 'w' : 'd', pairs, failed, interrupted);
    }
}

static void clock_evidence(void)
{
    uint64_t t0 = rec_time(), c0 = rec_cycle(), t1, c1;

    do
        t1 = rec_time();
    while (t1 - t0 < 250000); /* 10 ms on the board */
    c1 = rec_cycle();
    printf("cost-calib: clock cycle=%llu time=%llu\n",
           (unsigned long long) (c1 - c0), (unsigned long long) (t1 - t0));
}

/* Cycles of one step of a chase whose misses follow each other at once.
 *
 * A victim can leave through a buffer while the hart goes on, so a part of its
 * write-back can lie outside of d3 of a single miss. With no pause between the
 * misses it has nowhere to hide. calib-report.py compares the two.
 */
static void sustained_evidence(void)
{
    uint64_t best[2] = {UINT64_MAX, UINT64_MAX};

    for (int i = 0; i < 64; i++) {
        for (int dirty = 0; dirty < 2; dirty++) {
            uint64_t t;

            chase(dirty); /* the lines that the next one evicts */
            t = rec_cycle();
            chain = (dirty ? calib_chase_dirty : calib_chase_clean)(
                chain, steps[dirty], 1, FLUSH);
            t = rec_cycle() - t;
            if (t < best[dirty])
                best[dirty] = t;
        }
    }
    printf("cost-calib: sustained steps=%d clean=%llu dirty=%llu\n", FLUSH,
           (unsigned long long) best[0], (unsigned long long) best[1]);
}

/* instret over one kernel call. Far more than the code of U-mode around it, or the
 * counter stops in S-mode (PMDS of the C906) and no interrupt would show in it.
 */
static uint64_t call_instret(void)
{
    uint64_t n = rec_instret(), pa;

    (void) physical(&cell, &pa);
    return rec_instret() - n;
}

/* The checks that every sample rests on have to work at all. 0 or 3. */
static int counters_usable(void)
{
    const struct calib_probe *p = calib_probes;
    unsigned exact = 0, data = 0, insn = 0;
    uint64_t call = call_instret();

    for (int i = 0; i < 200; i++) {
        uint64_t a[4] = {1, 1, 0, 0};
        struct calib_raw r;

        p->run(a, &r);
        exact += r.instret == probe_instret(p);
    }
    chase(0);
    for (unsigned i = 0; i < BATCH; i++) {
        data += steps[0][i].event == 1;
        insn += fetch().event != 0;
    }
    printf("cost-calib: counters instret_exact=%u/200 call_instret=%llu "
           "dcache_miss=%u/%d icache_miss=%u/%d\n",
           exact, (unsigned long long) call, data, BATCH, insn, BATCH);
    if ((!instret || (exact >= 100 && call >= CALL_INSTRET)) &&
        (!hpm || (data >= BATCH / 2 && insn >= BATCH / 2)))
        return 0;
    printf("cost-calib: UNSUPPORTED instret (in U-mode and S-mode) or the "
           "cache miss events do not count\n");
    return 3;
}

/* Load L2 of path chan: pulses that wait on a channel. */
static int queue_pulses(unsigned depth)
{
    int chid = channel_create(0), coid = -1;

    if (chid != -1)
        coid = connect_attach(0, getpid(), chid, RTMUX_SIDE_CHANNEL, 0);
    for (unsigned i = 0; coid != -1 && i < depth; i++)
        if (msg_send_notification(coid, 10, 2, (int) i) == -1)
            coid = -1;
    if (coid == -1)
        printf("cost-calib: FAIL %u queued pulses: %s\n", depth, strerror(errno));
    else
        printf("LOAD L2 depth=%u\n", depth);
    return coid == -1 ? -1 : 0;
}

int main(int argc, char **argv)
{
    unsigned depth = 0;
    int rc;
    pthread_t spinner;

    if (argc == 2 && !strcmp(argv[1], "--read-counters"))
        return read_counters();
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--load"))
            load = 1;
        else if (!strcmp(argv[i], "--no-hpm"))
            hpm = 0;
        else if (!strcmp(argv[i], "--no-instret"))
            instret = 0;
        else if (!irq_source_arg(&gpio, argv[i]) &&
                 !rec_option(argv[i], "--samples=", &samples) &&
                 !rec_option(argv[i], "--depth=", &depth)) {
            printf("cost-calib: unknown argument %s\n", argv[i]);
            return 2;
        }
    }
    if (gpio.rtc)
        hpm = 0;
    if ((rc = counters_readable(argv[0])))
        return rc;
    rec = rec_alloc(samples);
    if (!rec || rec_priority(60))
        return 1;
    printf("cost-calib: samples=%u warmup=%d hpm=%d instret=%d\n", samples,
           REC_WARMUP, hpm, instret);
    if ((rc = mega_setup()) || (rc = pages_setup()) || (rc = counters_usable()))
        return rc;
    if ((load && rec_load_start(&spinner)) || (depth && queue_pulses(depth)))
        return 1;
    clock_evidence();
    for (int c = 0; c < CLS_GPIO; c++)
        if (probe_class(c))
            return 1;
    if (gpio_class() || miss_class() || wb_class() || walk_class())
        return 1;
    lrsc_evidence();
    sustained_evidence();
    for (size_t i = 0; i < sizeof kernel_classes / sizeof kernel_classes[0]; i++)
        printf("cost-calib: missing class=%s owner=kernel\n", kernel_classes[i]);
    printf("cost-calib: missing class=C_hw owner=gpio-loopback\n");
    if (load)
        rec_load_stop(spinner);
    return 0;
}
