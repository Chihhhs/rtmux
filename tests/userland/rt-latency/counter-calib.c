/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* counter-calib - raw readings of the C906 counters (task A).
 *
 * Needs rtmux.cycles=1, since rdcycle and rdinstret trap in U-mode otherwise;
 * the HPM part also needs rtmux.hpm=1 and is skipped with --no-hpm, for QEMU,
 * which has no T-Head events.
 *
 * The fixture prints rows and judges only that it could take them. The gate on
 * their values is scripts/milkv-duo/counters-report.py, on the host, because it
 * compares boots.
 *
 *   counter-calib: loop n=<n> instret=<d> cycle=<d> time=<d> irq0=<n> irq1=<n>
 *   counter-calib: ratio cycle=<d> time=<d>
 *   counter-calib: sweep bytes=<n> icmiss=<d> dcmiss=<d> intoff=<d> cycle=<d>
 */

#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#define SAMPLES 30
#define SWEEP_BYTES (1024 * 1024)
#define LINE 64

struct counter_raw {
    uint64_t instret, cycle, time;
};

extern void counter_loop(uint64_t n, struct counter_raw *r);

#define RD(name)                                       \
    ({                                                 \
        uint64_t v_;                                   \
        __asm__ volatile("csrr %0, " name : "=r"(v_)); \
        v_;                                            \
    })

/* Timer interrupts hart 0 has taken (timer.0.intr of /sys/kstats). It is the
 * only interrupt source in this mode: no driver is started before it.
 */
static int irq_count(uint64_t *out)
{
    static char buf[16384];
    static const char key[] = "timer.0.intr=";
    size_t len = 0;
    ssize_t n;
    char *p;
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

static int loops(uint64_t n)
{
    for (int i = 0; i < SAMPLES; i++) {
        struct counter_raw r;
        uint64_t irq0, irq1;

        if (irq_count(&irq0)) {
            printf("counter-calib: FAIL no timer.0.intr in /sys/kstats\n");
            return -1;
        }
        counter_loop(n, &r);
        if (irq_count(&irq1))
            return -1;
        printf(
            "counter-calib: loop n=%llu instret=%llu cycle=%llu time=%llu "
            "irq0=%llu irq1=%llu\n",
            (unsigned long long) n, (unsigned long long) r.instret,
            (unsigned long long) r.cycle, (unsigned long long) r.time,
            (unsigned long long) irq0, (unsigned long long) irq1);
    }
    return 0;
}

static void ratio(uint64_t ticks)
{
    uint64_t t0 = RD("time"), c0 = RD("cycle"), t1, c1;

    do
        t1 = RD("time");
    while (t1 - t0 < ticks);
    c1 = RD("cycle");
    printf("counter-calib: ratio cycle=%llu time=%llu\n",
           (unsigned long long) (c1 - c0), (unsigned long long) (t1 - t0));
}

/* One load per line over 1 MiB, far above the D-cache, in address order: with
 * the prefetcher on, most of the misses it would take are hidden.
 */
static int sweep(void)
{
    volatile uint64_t *p = mmap(NULL, SWEEP_BYTES, PROT_READ | PROT_WRITE,
                                MAP_PRIVATE | MAP_ANON, NOFD, 0);

    if (p == MAP_FAILED) {
        printf("counter-calib: FAIL mmap: %s\n", strerror(errno));
        return -1;
    }
    for (size_t i = 0; i < SWEEP_BYTES / sizeof *p; i++)
        p[i] = i;
    for (int k = 0; k < SAMPLES; k++) {
        uint64_t i0 = RD("hpmcounter3"), d0 = RD("hpmcounter4"),
                 o0 = RD("hpmcounter5"), c0 = RD("cycle");

        for (size_t i = 0; i < SWEEP_BYTES / sizeof *p; i += LINE / sizeof *p)
            (void) p[i];

        uint64_t c1 = RD("cycle"), o1 = RD("hpmcounter5"),
                 d1 = RD("hpmcounter4"), i1 = RD("hpmcounter3");

        printf(
            "counter-calib: sweep bytes=%d icmiss=%llu dcmiss=%llu "
            "intoff=%llu cycle=%llu\n",
            SWEEP_BYTES, (unsigned long long) (i1 - i0),
            (unsigned long long) (d1 - d0), (unsigned long long) (o1 - o0),
            (unsigned long long) (c1 - c0));
    }
    return 0;
}

int main(int argc, char **argv)
{
    uint64_t ratio_ticks = 250000000; /* 10 s at 25 MHz */
    int hpm = 1;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--no-hpm"))
            hpm = 0;
        else if (!strncmp(argv[i], "--ratio-ticks=", 14))
            ratio_ticks = strtoull(argv[i] + 14, NULL, 0);
        else {
            printf("usage: counter-calib [--no-hpm] [--ratio-ticks=N]\n");
            return 2;
        }
    }

    if (loops(100) || loops(10000))
        return 1;
    ratio(ratio_ticks);
    if (hpm && sweep())
        return 1;
    return 0;
}
