/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* sem-pair - metric M5: one uncontended sem_trywait and sem_post.
 *
 *   sem-pair [--samples=100000] [--load]
 *
 * t3 - t0 of a record is the pair, t2 - t0 the sem_trywait alone, t1 - t0 two
 * stamps with nothing between. Needs rtmux.cycles=1.
 */

#include <semaphore.h>

#include "rt-record.h"

int main(int argc, char **argv)
{
    unsigned samples = 100000;
    int load = 0, rc = 0;
    struct rt_record *rec;
    pthread_t spinner;
    sem_t sem;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--load"))
            load = 1;
        else if (!rec_option(argv[i], "--samples=", &samples)) {
            printf("sem-pair: unknown argument %s\n", argv[i]);
            return 2;
        }
    }
    rec = rec_alloc(samples);
    if (!rec || rec_priority(60) || (load && rec_load_start(&spinner)))
        return 1;
    if (sem_init(&sem, 0, 1) == -1) {
        printf("sem-pair: FAIL sem_init: %s\n", strerror(errno));
        return 1;
    }
    for (unsigned i = 0; i < samples + REC_WARMUP; i++) {
        uint64_t a = rec_cycle(), t0 = rec_cycle(), t2, t3;
        int take = sem_trywait(&sem), put;

        t2 = rec_cycle();
        put = sem_post(&sem);
        t3 = rec_cycle();
        if (take || put) {
            printf("sem-pair: FAIL pair %u: %s\n", i, strerror(errno));
            rc = 1;
            break;
        }
        if (i >= REC_WARMUP) {
            struct rt_record *r = &rec[i - REC_WARMUP];

            r->seq = i - REC_WARMUP;
            r->d1 = rec_span(t0 - a);
            r->d2 = rec_span(t2 - t0);
            r->d3 = rec_span(t3 - t0);
        }
    }
    if (load)
        rec_load_stop(spinner);
    return rc || rec_print("M5", "sem", "cycle", rec, samples, REC_WARMUP);
}
