/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* tickless-active - metric M7: the timer interrupts a highest-priority
 * SCHED_FIFO spinner takes in 60 s.
 *
 *   tickless-active [--ticks=1500000000]
 *
 * The spinner only polls the time counter. On an instrumented kernel every
 * interrupt gives a record: t1 - t0 its cycles from the trap vector to just
 * before the return, t2 - t0 the CLOCK_OWNER_* whose deadline had passed (0: a
 * plain tick), t3 - t0 the time tick since the start at which it was seen. The
 * count itself comes from timer.0.intr of /sys/kstats, so a plain kernel
 * reports it too.
 */

#include <fcntl.h>

#include "rt-record.h"

/* More than 60 s at 1 kHz can give, with room for other owners. */
#define MAX_RECORDS 200000

static long long timer_interrupts(void)
{
    static char buf[32768];
    size_t used = 0;
    ssize_t n;
    char *p;
    int fd = open("/sys/kstats", O_RDONLY);

    if (fd == -1)
        return -1;
    while (used < sizeof buf - 1 &&
           (n = read(fd, buf + used, sizeof buf - 1 - used)) > 0)
        used += (size_t) n;
    close(fd);
    buf[used] = 0;
    p = strstr(buf, "timer.0.intr=");
    return p ? strtoll(p + 13, NULL, 10) : -1;
}

int main(int argc, char **argv)
{
    unsigned ticks = 1500000000U;
    struct _cost_calib arm = {.op = _COST_CALIB_STAMP_ARM,
                              .value = _COST_CALIB_STAMP_TIMER};
    struct _irq_stamp s;
    struct _cost_calib get = {.op = _COST_CALIB_STAMP_READ,
                              .addr = (uintptr_t) &s};
    struct rt_record *rec;
    unsigned n = 0;
    long long before, after;
    uint64_t start, now, drain;
    int stamps;

    for (int i = 1; i < argc; i++) {
        char *end;
        unsigned long v = 0;

        if (!strncmp(argv[i], "--ticks=", 8))
            v = strtoul(argv[i] + 8, &end, 0);
        if (!v || *end || v > 0xffffffffUL) {
            printf("tickless-active: bad argument %s\n", argv[i]);
            return 2;
        }
        ticks = (unsigned) v;
    }
    rec = rec_alloc(MAX_RECORDS);
    if (!rec || rec_priority(sched_get_priority_max(SCHED_FIFO)))
        return 1;
    before = timer_interrupts();
    stamps = thread_ctl(RTMUX_TCTL_COST_CALIB, &arm) != -1;
    start = drain = rec_time();
    do {
        now = rec_time();
        /* Every 0.25 s, so that the kernel's ring of 1024 never fills. */
        if (stamps && (now - drain > 6250000 || now - start >= ticks)) {
            drain = now;
            while (n < MAX_RECORDS &&
                   thread_ctl(RTMUX_TCTL_COST_CALIB, &get) != -1) {
                if (s.seq != n) {
                    printf("tickless-active: FAIL stamp %u is %u\n", n, s.seq);
                    return 1;
                }
                rec[n].seq = n;
                rec[n].d1 = rec_span(s.event - s.entry);
                rec[n].d2 = s.extra;
                rec[n].d3 = rec_span(now - start);
                n++;
            }
            if (n == MAX_RECORDS || errno != EAGAIN) {
                printf("tickless-active: FAIL stamps lost after %u\n", n);
                return 1;
            }
        }
    } while (now - start < ticks);
    after = timer_interrupts();
    if (before < 0 || after < before) {
        printf("tickless-active: FAIL no timer.0.intr in /sys/kstats\n");
        return 1;
    }
    printf("tickless-active: ticks=%llu interrupts=%lld stamped=%d records=%u\n",
           (unsigned long long) (now - start), after - before, stamps, n);
    if (stamps)
        return rec_print("M7", "-", "cycle", rec, n, 0) ? 1 : 0;
    return 0;
}
