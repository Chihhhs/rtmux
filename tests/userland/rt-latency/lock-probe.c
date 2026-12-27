/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* lock-probe - metric M5: one outermost kernel lock pair, timed in the kernel
 * (kernel/core/lock-probe.c).
 *
 *   lock-probe [--samples=100000] [--load]
 *
 * t3 - t0 of a record is the pair as every caller has it on this kernel, t2 - t0
 * the pair without the interrupts-off instrumentation, t1 - t0 two stamps with
 * nothing between. Exit status 3 without CONFIG_INSTRUMENTATION.
 */

#include "rt-record.h"

int main(int argc, char **argv)
{
    unsigned samples = 100000;
    int load = 0, rc = 0;
    struct rt_record *rec;
    pthread_t spinner;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--load"))
            load = 1;
        else if (!rec_option(argv[i], "--samples=", &samples)) {
            printf("lock-probe: unknown argument %s\n", argv[i]);
            return 2;
        }
    }
    rec = rec_alloc(samples);
    if (!rec || rec_priority(60) || (load && rec_load_start(&spinner)))
        return 1;
    for (unsigned i = 0; i < samples + REC_WARMUP; i++) {
        struct _cost_calib c = {.op = _COST_CALIB_LOCK};

        if (thread_ctl(RTMUX_TCTL_COST_CALIB, &c) == -1) {
            rc = errno == EINVAL && i == 0 ? 3 : 1;
            printf("lock-probe: %s %s\n", rc == 3 ? "UNSUPPORTED" : "FAIL",
                   strerror(errno));
            break;
        }
        if (i >= REC_WARMUP) {
            struct rt_record *r = &rec[i - REC_WARMUP];

            r->seq = i - REC_WARMUP;
            r->d1 = rec_span(c.eoi_addr);
            r->d2 = rec_span(c.addr);
            r->d3 = rec_span(c.result);
        }
    }
    if (load)
        rec_load_stop(spinner);
    if (rc)
        return rc;
    return rec_print("M5", "lock", "cycle", rec, samples, REC_WARMUP) ? 1 : 0;
}
