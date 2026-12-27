/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* chan-load - metric M2: the latency of one device interrupt, on both ways into
 * a process, and with a loaded channel.
 *
 *   chan-load --path=ist|chan [--samples=1000000] [--load] [--depth=256]
 *             [--no-hpm] --in= --out= --base= --irq=  |  --rtc
 *
 * ist:  interrupt_attach_thread. t2 is the thread's first instruction after
 *       interrupt_wait; it posts a semaphore, and t3 is the first instruction of
 *       the thread waiting for that.
 * chan: __interrupt_attach_event with a notification to a channel. t2 is taken
 *       in the kernel once the event has been delivered, t3 is the receiver's
 *       first instruction after its receive.
 * --depth=N (load L2, chan only): N distinct lower-priority notifications stay
 *       queued on the channel. A receive then never blocks, so no thread is
 *       woken and t3 is unused. The kernel records the queue length found by
 *       each insertion, and any other than N fails the run.
 * --load (load L1): the time between two edges is spent spinning at the lowest
 *       priority, which is where the edge comes from as well.
 *
 * t1 and the kernel's t2 need CONFIG_INSTRUMENTATION and stay unused without it.
 * One edge is outstanding at a time; the next comes 50 to 150 us after the last
 * one was handled.
 */

#include <semaphore.h>
#include <sys/syspage.h>

#include "irq-source.h"
#include "rt-record.h"

#define PRIO_HANDLER 62 /* the interrupt thread of path ist */
#define PRIO_WOKEN 61
#define PRIO_FIRE 60
#define PRIO_LOAD 1
#define PRIO_QUEUED 10
#define CODE_IRQ 1
#define CODE_QUEUED 2
#define BATCH 512 /* half of the kernel's ring */
#define LOST_TICKS 2500000 /* 100 ms on the board, 250 ms on QEMU virt */

extern struct syspage_entry *_syspage_ptr;

static struct irq_source src = {.in = -1, .out = -1};
static int chid, coid, attach_id;
static sem_t woken;
static volatile uint64_t t2, t3;
static volatile unsigned handled;
static const char *volatile broken;

static struct {
    uint64_t t0, t3;
} batch[BATCH];
static unsigned foreign_claims;

static void done_with_irq(void)
{
    irq_source_clear(&src);
    if (__interrupt_unmask(src.vector, attach_id) == -1)
        broken = "unmask";
}

static void *ist_handler(void *arg)
{
    if (rec_priority(PRIO_HANDLER) || thread_ctl(RTMUX_TCTL_IO, 0) == -1 ||
        (attach_id = interrupt_attach_thread(src.vector, 0)) == -1) {
        broken = "attach_thread";
        return arg;
    }
    for (;;) {
        if (interrupt_wait(0, NULL) == -1) {
            broken = "interrupt_wait";
            return arg;
        }
        t2 = rec_cycle();
        done_with_irq();
        (void) sem_post(&woken);
    }
}

static void *ist_woken(void *arg)
{
    if (rec_priority(PRIO_WOKEN)) {
        broken = "priority";
        return arg;
    }
    for (;;) {
        if (sem_wait(&woken) == -1)
            continue;
        t3 = rec_cycle();
        handled++;
    }
}

static int receive_irq(void)
{
    struct _notification n;

    if (msg_receive_notification(chid, &n, sizeof n, NULL) != 0)
        broken = "receive";
    t3 = rec_cycle();
    if (!broken && n.code != CODE_IRQ)
        broken = "a queued notification came first";
    return broken ? -1 : 0;
}

static void *chan_receiver(void *arg)
{
    if (rec_priority(PRIO_WOKEN) || thread_ctl(RTMUX_TCTL_IO, 0) == -1) {
        broken = "priority";
        return arg;
    }
    while (receive_irq() == 0) {
        done_with_irq();
        handled++;
    }
    return arg;
}

static int channel_setup(unsigned depth)
{
    struct sigevent ev;

    chid = channel_create(0);
    if (chid == -1 ||
        (coid = connect_attach(0, getpid(), chid, RTMUX_SIDE_CHANNEL, 0)) == -1)
        return -1;
    /* Another value each time, or they would fold into one entry. */
    for (unsigned i = 0; i < depth; i++)
        if (msg_send_notification(coid, PRIO_QUEUED, CODE_QUEUED, (int) i) != 0)
            return -1;
    SIGEV_NOTIFICATION_INIT(&ev, coid, PRIO_WOKEN, CODE_IRQ, 0);
    attach_id = __interrupt_attach_event(src.vector, &ev, 0);
    return attach_id == -1 ? -1 : 0;
}

static int stamp_request(uint32_t op, uint32_t value, struct _irq_stamp *s)
{
    struct _cost_calib c = {
        .op = op, .value = value, .addr = (uintptr_t) s};

    return thread_ctl(RTMUX_TCTL_COST_CALIB, &c);
}

/* Metric M6: the interrupts-off windows of this run, one line a lock class. */
static void print_irqoff(void)
{
    struct _cost_calib c = {.op = _COST_CALIB_IRQOFF};

    for (; thread_ctl(RTMUX_TCTL_COST_CALIB, &c) != -1; c.value++)
        if (c.result)
            printf("IRQOFF class=%u n=%llu max=%llu p99=%llu\n",
                   (unsigned) c.value, (unsigned long long) c.result,
                   (unsigned long long) c.addr,
                   (unsigned long long) c.eoi_addr);
}

/* Give the kernel's stamps of n samples to rec. A claim between a sample's t0
 * and its last stamp is that sample's; one outside is another device's.
 */
static int take_stamps(struct rt_record *rec, unsigned n, int chan)
{
    struct _irq_stamp s;
    unsigned i = 0, got = 0;

    while (stamp_request(_COST_CALIB_STAMP_READ, 0, &s) != -1) {
        while (i < n && s.entry > batch[i].t3)
            i++;
        if (i == n || s.entry < batch[i].t0 || (chan && !s.event)) {
            foreign_claims++;
            continue;
        }
        rec[i].d1 = rec_span(s.entry - batch[i].t0);
        if (chan)
            rec[i].d2 = rec_span(s.event - batch[i].t0);
        got++;
    }
    if (errno == EAGAIN && got == n)
        return 0;
    printf("chan-load: FAIL %u of %u kernel stamps: %s\n", got, n,
           strerror(errno));
    return -1;
}

int main(int argc, char **argv)
{
    unsigned samples = 1000000, depth = 0, in_batch = 0, total, rnd = 2463534242;
    int chan = -1, load = 0, hpm = 1, stamps, rc;
    uint64_t masked = 0, instret = 0, gap_unit;
    struct rt_record *rec, *spare;
    pthread_t t;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--path=ist"))
            chan = 0;
        else if (!strcmp(argv[i], "--path=chan"))
            chan = 1;
        else if (!strcmp(argv[i], "--load"))
            load = 1;
        else if (!strcmp(argv[i], "--no-hpm"))
            hpm = 0;
        else if (!irq_source_arg(&src, argv[i]) &&
                 !rec_option(argv[i], "--samples=", &samples) &&
                 !rec_option(argv[i], "--depth=", &depth)) {
            printf("chan-load: unknown argument %s\n", argv[i]);
            return 2;
        }
    }
    if (chan == -1 || (depth && !chan)) {
        printf("chan-load: needs --path=ist or --path=chan (--depth is for "
               "chan)\n");
        return 2;
    }
    if ((rc = irq_source_open(&src, "chan-load")))
        return rc;
    rec = rec_alloc(samples);
    spare = rec_alloc(BATCH);
    if (!rec || !spare || rec_priority(PRIO_FIRE))
        return 1;
    stamps =
        stamp_request(_COST_CALIB_STAMP_ARM, _COST_CALIB_STAMP_PLIC, NULL) != -1;
    if (depth && !stamps) {
        printf("chan-load: UNSUPPORTED --depth needs CONFIG_INSTRUMENTATION\n");
        return 3;
    }
    if (chan ? channel_setup(depth) : sem_init(&woken, 0, 0)) {
        printf("chan-load: FAIL setup: %s\n", strerror(errno));
        return 1;
    }
    /* They have a higher priority, so each is waiting when create returns. */
    if ((chan && !depth && pthread_create(&t, NULL, chan_receiver, NULL)) ||
        (!chan && (pthread_create(&t, NULL, ist_handler, NULL) ||
                   pthread_create(&t, NULL, ist_woken, NULL))) ||
        broken) {
        printf("chan-load: FAIL threads: %s\n", broken ? broken : "create");
        return 1;
    }
    if (load && rec_priority(PRIO_LOAD))
        return 1;
    /* 50 us in ticks of the time counter. */
    gap_unit = SYSPAGE_ENTRY(qtime)->cycles_per_sec / 20000;
    if (stamps)
        stamp_request(_COST_CALIB_IRQOFF_RESET, 0, NULL);
    if (hpm)
        __asm__ volatile("csrr %0, hpmcounter5" : "=r"(masked));

    total = samples + REC_WARMUP;
    for (unsigned i = 0; i < total; i++) {
        struct rt_record *r = i < REC_WARMUP ? &spare[in_batch]
                                             : &rec[i - REC_WARMUP];
        unsigned before = handled;
        uint64_t t0, wait, gap, n0;

        rnd ^= rnd << 13;
        rnd ^= rnd >> 17;
        rnd ^= rnd << 5;
        gap = gap_unit + rnd % (2 * gap_unit);
        n0 = rec_instret();
        for (wait = rec_time(); rec_time() - wait < gap;)
            ;
        instret += rec_instret() - n0;

        wait = rec_time();
        t0 = rec_cycle();
        irq_source_fire(&src);
        if (depth) {
            struct _irq_stamp s;

            do {
                rc = stamp_request(_COST_CALIB_STAMP_READ, 0, &s);
            } while ((rc == -1 && errno == EAGAIN) || (rc != -1 && !s.event)
                         ? rec_time() - wait < LOST_TICKS
                         : 0);
            if (rc == -1 || !s.event) {
                broken = "no interrupt";
            } else if (s.extra != depth) {
                printf("chan-load: depth %u at sample %u\n", s.extra, i);
                broken = "the queue had another length";
            } else if (receive_irq() == 0) {
                done_with_irq();
                r->d1 = rec_span(s.entry - t0);
                r->d2 = rec_span(s.event - t0);
            }
        } else {
            while (handled == before && !broken)
                if (rec_time() - wait > LOST_TICKS)
                    broken = "no interrupt";
            batch[in_batch].t0 = t0;
            batch[in_batch].t3 = t3;
            if (!chan)
                r->d2 = rec_span(t2 - t0);
            r->d3 = rec_span(t3 - t0);
        }
        if (broken) {
            printf("chan-load: FAIL sample %u: %s\n", i, broken);
            return 1;
        }
        r->seq = i - REC_WARMUP;
        in_batch++;
        if (in_batch == BATCH || i + 1 == total || i + 1 == REC_WARMUP) {
            if (stamps && !depth &&
                take_stamps(r - (in_batch - 1), in_batch, chan))
                return 1;
            in_batch = 0;
        }
    }
    if (hpm) {
        uint64_t end;

        __asm__ volatile("csrr %0, hpmcounter5" : "=r"(end));
        printf("EVENT24 metric=M2 total=%llu edges=%u\n",
               (unsigned long long) (end - masked), total);
    }
    if (stamps)
        print_irqoff();
    if (load)
        printf("LOAD L1 instret=%llu\n", (unsigned long long) instret);
    if (depth)
        printf("LOAD L2 depth=%u insertions=%u\n", depth, total);
    printf("chan-load: stamps=%d foreign_claims=%u\n", stamps, foreign_claims);
    return rec_print("M2", chan ? "chan" : "ist", "cycle", rec, samples,
                     REC_WARMUP)
               ? 1
               : 0;
}
