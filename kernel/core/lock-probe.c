/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * RTMUX_TCTL_COST_CALIB, _COST_CALIB_LOCK: the uncontended cost of one
 * outermost kernel lock pair (metric M5). CONFIG_INSTRUMENTATION and root only.
 */

#include <core/globals.h>
#include <cpu-inline.h>
#include <irq-stamp.h>
#include <lock.h>

static kspinlock_t probe_lock = {
    .spin.name = "probe_lock",
    .class_id = LOCK_CLASS_DEBUG,
    .owner_hart = 0xFF,
};

/* Three spans in cycles, each of one round: result is kspinlock_lock and
 * kspinlock_unlock as every caller has them, addr the same pair without the
 * interrupts-off instrumentation, eoi_addr two stamps with nothing between.
 * Interrupts are on at each start, so a round can contain an interrupt.
 */
void lock_probe(struct _cost_calib *c)
{
    struct pcpu *pcpu = &pcpu_array[get_cpunum()];
    uint64_t t0, t1, t2, t3;

    t0 = r_cycle();
    kspinlock_lock(&probe_lock);
    kspinlock_unlock(&probe_lock);
    t1 = r_cycle();

    interrupt_lock(&probe_lock.spin);
    pcpu->pc_kspin_depth++;
    probe_lock.owner_hart = (uint8_t) get_cpunum();
    __asm__ volatile("" ::: "memory");
    probe_lock.owner_hart = 0xFF;
    pcpu->pc_kspin_depth--;
    interrupt_unlock(&probe_lock.spin);
    t2 = r_cycle();
    t3 = r_cycle();

    c->result = t1 - t0;
    c->addr = t2 - t1;
    c->eoi_addr = t3 - t2;
}
