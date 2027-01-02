/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* What cost-calib.c and cost-calib.S share. */

#ifndef RT_LATENCY_COST_CALIB_H
#define RT_LATENCY_COST_CALIB_H

#define CALIB_BLOCK 1000 /* instructions of a block */
#define CALIB_LINE 64
#define CALIB_Y 1024 /* walk: the second line, from the first, in its page */

/* Cost classes, in the order they are measured and printed. */
#define CALIB_ALU 0
#define CALIB_LOAD 1
#define CALIB_STORE 2
#define CALIB_MUL 3
#define CALIB_DIV 4
#define CALIB_AMO 5
#define CALIB_LRSC 6
#define CALIB_FENCE_BLOCK 7
#define CALIB_FENCE 8
#define CALIB_BRANCH 9
#define CALIB_CSR_CYCLE 10
#define CALIB_CSR_TIME 11
#define CALIB_CSR_FCSR 12
#define CALIB_MMIO_READ 13 /* both are class mmio:gpio */
#define CALIB_MMIO_WRITE 14

#ifndef __ASSEMBLER__
#include <stdint.h>

/* d1 is the empty bracket and d3 the whole one, of the second of two passes.
 * instret counts both passes, so an interrupt in the first one shows, too.
 */
struct calib_raw {
    uint64_t d1, d3, instret, aux;
};

struct calib_probe {
    void (*run)(const uint64_t arg[4], struct calib_raw *out);
    const char *name;
    const char *top, *last; /* one pass is the instructions from top to last */
    int32_t cls;
    int32_t adjust; /* executed less the written instructions of a pass */
};
extern const struct calib_probe calib_probes[], calib_probes_end[];

/* One line of the scratch buffer per four steps. event is the change of the
 * D-cache read miss counter over the first load.
 */
struct calib_step {
    uint32_t miss, hit, event, instret;
};

/* flush untimed steps along the chain at p, then n timed ones of two passes.
 * Returns where the chain goes on. The dirty one leaves every line modified.
 */
void *calib_chase_clean(void *p, struct calib_step *out, long n, long flush);
void *calib_chase_dirty(void *p, struct calib_step *out, long n, long flush);
extern const char calib_chase_clean_top[], calib_chase_clean_last[];
extern const char calib_chase_dirty_top[], calib_chase_dirty_last[];

struct calib_walk_raw {
    uint64_t walk, miss, walk_event, miss_event, instret;
};
/* Loads lines addresses from sweep on, 64 bytes apart, then page and
 * page + CALIB_Y.
 */
void calib_walk_clean(const void *sweep, const void *page,
                      struct calib_walk_raw *out, long lines);
/* The same, and every line of the sweep is modified. */
void calib_walk_dirty(const void *sweep, const void *page,
                      struct calib_walk_raw *out, long lines);
extern const char calib_walk_clean_start[], calib_walk_clean_end[],
    calib_walk_dirty_start[], calib_walk_dirty_end[];

struct calib_fetch_raw {
    uint64_t cold, warm, event, instret;
};
/* Jumps to primer, then twice to slot; each holds a copy of calib_slot. */
void calib_fetch(const void *primer,
                 const void *slot,
                 struct calib_fetch_raw *out);
extern const char calib_fetch_top[], calib_fetch_last[];
extern const unsigned char calib_slot[CALIB_LINE];

/* n pairs of LR and SC on cell; returns how many SC failed. */
long calib_count_d(uint64_t *cell, long n, uint64_t *instret);
long calib_count_w(uint64_t *cell, long n, uint64_t *instret);
#define CALIB_LRSC_INSTRET(n) (6 * (uint64_t) (n) + 1)
#endif

#endif
