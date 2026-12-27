/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef _KERNEL_IRQ_STAMP_H
#define _KERNEL_IRQ_STAMP_H

/* Trap-path stamps of the measurement fixtures (kernel/irq/stamp.c), present
 * only under CONFIG_INSTRUMENTATION.
 */

#include <stdbool.h>
#include <stdint.h>
#include <sys/rtmux-core.h>

#if defined(CONFIG_INSTRUMENTATION)
static inline uint64_t r_cycle(void)
{
    uint64_t v;

    __asm__ volatile("rdcycle %0" : "=r"(v));
    return v;
}

/* Trap side, in this order for one PLIC claim. entry is the cycle CSR at the
 * trap vector; depth is the length of a channel's send queue before an entry is
 * added to it; event is taken when an attached event has been delivered.
 */
void irq_stamp_claim(unsigned cpu, uint64_t entry);
void irq_stamp_depth(unsigned depth);
void irq_stamp_event(unsigned cpu);
void irq_stamp_claim_end(unsigned cpu);

/* One timer interrupt, stamped just before the trap returns. */
void irq_stamp_timer(unsigned cpu, uint64_t entry, unsigned owner);
bool irq_stamp_timer_armed(unsigned cpu);
bool irq_stamp_armed(unsigned cpu);

/* Fixture side, through RTMUX_TCTL_COST_CALIB. */
int irq_stamp_arm(uint32_t mode);
int irq_stamp_next(struct _irq_stamp *out);

void lock_probe(struct _cost_calib *c);
#endif

#endif
