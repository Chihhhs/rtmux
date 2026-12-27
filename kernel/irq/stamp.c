/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Kernel stamps of the interrupt fixtures: one ring per hart, armed and drained
 * by RTMUX_TCTL_COST_CALIB. CONFIG_INSTRUMENTATION only. The rings are written
 * in trap context with interrupts off and read by a thread on the same hart
 * with interrupts off, so they need no lock; a drain on another hart would read
 * that hart's own ring.
 */

#include <core/globals.h>
#include <cpu-inline.h>
#include <irq-stamp.h>

#define STAMP_RING 1024 /* power of two; 32 KiB a hart */

struct stamp_ring {
    uint32_t mode;    /* _COST_CALIB_STAMP_* */
    uint32_t open;    /* a claim is being dispatched */
    uint32_t claims;  /* records since armed */
    uint32_t drained; /* records read since armed */
    struct _irq_stamp rec[STAMP_RING];
};

static struct stamp_ring rings[CONFIG_PROCESSORS_MAX];

static struct _irq_stamp *next_record(struct stamp_ring *r, uint64_t entry)
{
    struct _irq_stamp *s = &r->rec[r->claims & (STAMP_RING - 1)];

    s->seq = r->claims;
    s->extra = _IRQ_STAMP_NONE;
    s->entry = entry;
    s->event = 0;
    return s;
}

void irq_stamp_claim(unsigned cpu, uint64_t entry)
{
    struct stamp_ring *r = &rings[cpu];

    if (r->mode != _COST_CALIB_STAMP_PLIC)
        return;
    (void) next_record(r, entry);
    r->open = 1;
}

void irq_stamp_depth(unsigned depth)
{
    struct stamp_ring *r = &rings[get_cpunum()];

    if (r->open)
        r->rec[r->claims & (STAMP_RING - 1)].extra = depth;
}

void irq_stamp_event(unsigned cpu)
{
    struct stamp_ring *r = &rings[cpu];

    if (r->open)
        r->rec[r->claims & (STAMP_RING - 1)].event = r_cycle();
}

void irq_stamp_claim_end(unsigned cpu)
{
    struct stamp_ring *r = &rings[cpu];

    if (r->open) {
        r->open = 0;
        r->claims++;
    }
}

bool irq_stamp_timer_armed(unsigned cpu)
{
    return rings[cpu].mode == _COST_CALIB_STAMP_TIMER;
}

bool irq_stamp_armed(unsigned cpu)
{
    return rings[cpu].mode != _COST_CALIB_STAMP_OFF;
}

void irq_stamp_timer(unsigned cpu, uint64_t entry, unsigned owner)
{
    struct stamp_ring *r = &rings[cpu];
    struct _irq_stamp *s = next_record(r, entry);

    s->extra = owner;
    s->event = r_cycle();
    r->claims++;
}

int irq_stamp_arm(uint32_t mode)
{
    unsigned long irqs;
    struct stamp_ring *r;

    if (mode > _COST_CALIB_STAMP_QUIET)
        return EINVAL;
    irqs = interrupt_save();
    r = &rings[get_cpunum()];
    r->mode = mode;
    r->open = r->claims = r->drained = 0;
    interrupt_restore(irqs);
    return EOK;
}

/* The next record not yet read. EAGAIN when there is none, EOVERFLOW when it
 * has been overwritten.
 */
int irq_stamp_next(struct _irq_stamp *out)
{
    unsigned long irqs = interrupt_save();
    struct stamp_ring *r = &rings[get_cpunum()];
    int rc = EOK;

    if (r->drained == r->claims)
        rc = EAGAIN;
    else if (r->claims - r->drained > STAMP_RING)
        rc = EOVERFLOW;
    else
        *out = r->rec[r->drained++ & (STAMP_RING - 1)];
    interrupt_restore(irqs);
    return rc;
}
