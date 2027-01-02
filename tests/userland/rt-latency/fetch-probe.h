/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* What fetch-probe.c and fetch-probe-code.S share.
 *
 * All code under test is copied into a pool of pages, so that the cache sets and
 * the page of every line are known. A page image is 64 lines:
 *
 *   engine page  lines 0 to 6   the engine, wait, load and store loops
 *   shape page   lines 8 to 47  one shape
 *   other pages  every line     two slots, at offset 0 and 32
 *
 * Tests without a shape use lines 48 to 63, so nothing under test shares a set
 * with the engine.
 */

#ifndef RT_LATENCY_FETCH_PROBE_H
#define RT_LATENCY_FETCH_PROBE_H

#define FP_LINE 64
#define FP_PAGE 4096
#define FP_ENTRY 8  /* where a shape is entered */
#define FP_RIGHT 12 /* the right way of a shape: four lines */
#define FP_LANDING 20
#define FP_SLED 24  /* FP_DEPTH lines of straight code that end in a return */
#define FP_OLD 40   /* the same, the target of the trained jump */
#define FP_DEPTH 8
#define FP_WRONG_ENTRY 36 /* of itlb_wrong, whose next page begins with it */
#define FP_SETTLE 400     /* turns of a wait: more than any fill takes */
#define FP_FREE 48 /* first line that no shape and no engine has */

#ifndef __ASSEMBLER__
#include <stdint.h>

/* One step of the engine: jump to target with a4 to a7 set. */
struct fetch_op {
    uint64_t target, a4, a5, a6, a7;
};

/* cycles: from the jump to the first instruction of the target, which stamps.
 * imiss, dmiss: events 0x02 and 0x0d from before the jump to after the return.
 * x, y: what the target left in t5 and t6, or 0.
 */
struct fetch_res {
    uint32_t cycles, imiss, dmiss, x, y;
};

/* Images. The engine is called in its copy:
 * void engine(const struct fetch_op *, struct fetch_res *, long n, uint64_t *)
 * The last argument gets the change of instret over all n steps.
 */
typedef void fetch_engine_fn(const struct fetch_op *, struct fetch_res *, long,
                             uint64_t *);
extern const unsigned char fetch_engine[], fetch_wait[], fetch_load[],
    fetch_store[], fetch_engine_end[], fetch_slot[];

struct fetch_shape {
    const unsigned char *image;
    const char *name;
    uint64_t pages;
};
extern const struct fetch_shape fetch_shapes[], fetch_shapes_end[];
#endif

#endif
