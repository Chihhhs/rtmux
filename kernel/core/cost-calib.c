/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * RTMUX_TCTL_COST_CALIB: requests of the measurement fixtures that U-mode
 * cannot make. CONFIG_INSTRUMENTATION only, and root only (stats_copyin).
 */

#include <core/globals.h>
#include <cpu-inline.h>
#include <irq-stamp.h>
#include <plic-regs.h>
#include <user-slice.h>
#include <paging.h>
#include <sys/mman.h>

#define PLIC_NUM_SOURCES 128
#define PLIC_REG(off)                                                         \
    ((volatile uint32_t *) ((uintptr_t) (plic_base + (unsigned long) (off)) + \
                            KERNEL_VIRT_BASE))
#define PLIC_OFF_PENDING 0x1000

/* Above the priority 1 of every other source, so the claim returns this one. */
#define CALIB_PRIORITY 7
/* Bound on the poll, and so on the time with interrupts off: 1 ms. */
#define CALIB_TIMEOUT_US 1000

static int writable_reg(process_t *prp, uint64_t va)
{
    if ((va & 3) || va >= KERNEL_VIRT_BASE)
        return 0;
    return (vm_ops->vaddrinfo(prp->pid, prp, (uintptr_t) va, NULL, NULL,
                              VI_NORMAL) &
            PROT_WRITE) != 0;
}

/* Store to a device register the caller has mapped, and time until the PLIC
 * shows the source pending. The source is claimed, acknowledged and completed
 * before interrupts come back, so it is never delivered; its enable bit and
 * priority are left as they were.
 */
static int store_to_pending(struct _cost_calib *c)
{
    unsigned hart = get_cpunum();
    uint32_t bit = 1U << (c->irq % 32);
    volatile uint32_t *reg = (volatile uint32_t *) (uintptr_t) c->addr;
    volatile uint32_t *eoi = (volatile uint32_t *) (uintptr_t) c->eoi_addr;
    volatile uint32_t *pend, *enable, *prio, *claim;
    uint64_t t0, t1, limit;
    uint32_t old_enable, old_prio, got;
    unsigned long irqs;
    int r = EOK;

    if (!plic_base)
        return ENODEV;
    pend = PLIC_REG(PLIC_OFF_PENDING + c->irq / 32 * 4);
    enable = PLIC_REG(PLIC_OFF_SENABLE(hart) + c->irq / 32 * 4);
    prio = PLIC_REG(PLIC_OFF_PRIORITY + c->irq * 4);
    claim = PLIC_REG(PLIC_OFF_SCLAIM(hart));

    irqs = interrupt_save();
    old_enable = *enable;
    old_prio = *prio;
    *prio = CALIB_PRIORITY;
    *enable = old_enable | bit;
    __asm__ volatile("fence iorw, iorw" ::: "memory");

    if (*pend & bit) {
        r = EBUSY; /* a leftover would end the span at once */
    } else {
        limit = r_time() + kopt.timebase_freq / 1000000 * CALIB_TIMEOUT_US;
        t0 = cpu_stamp();
        *reg = c->value;
        while (!(*pend & bit)) {
            if (r_time() > limit) {
                r = ETIMEDOUT;
                break;
            }
        }
        t1 = cpu_stamp();
        c->result = t1 - t0;
    }

    /* Also on the error paths, so that nothing stays pending. The device is
     * acknowledged before the completion, or a level source pends again.
     */
    got = *claim;
    *eoi = c->eoi_value;
    __asm__ volatile("fence iorw, iorw" ::: "memory");
    (void) *eoi; /* the write has reached the device */
    if (got)
        *claim = got;
    __asm__ volatile("fence iorw, iorw" ::: "memory");
    if (r == EOK && got != c->irq)
        r = EIO;
    c->pending_after = (*pend & bit) != 0;
    *enable = old_enable;
    *prio = old_prio;
    __asm__ volatile("fence iorw, iorw" ::: "memory");
    interrupt_restore(irqs);
    return r;
}

int cost_calib(thread_t *act, struct _cost_calib *c)
{
    process_t *prp = act->process;
    paddr_t pa;

    switch (c->op) {
    case _COST_CALIB_PHYS:
        if (c->addr >= KERNEL_VIRT_BASE ||
            vm_ops->vaddrinfo(prp->pid, prp, (uintptr_t) c->addr, &pa, NULL,
                              VI_NORMAL) == PROT_NONE)
            return EFAULT;
        c->result = (uint64_t) pa;
        return EOK;

    case _COST_CALIB_PENDING:
        if (c->irq == 0 || c->irq >= PLIC_NUM_SOURCES)
            return EINVAL;
        if (!writable_reg(prp, c->addr) || !writable_reg(prp, c->eoi_addr))
            return EFAULT;
        return store_to_pending(c);

    case _COST_CALIB_LOCK:
        lock_probe(c);
        return EOK;

    case _COST_CALIB_IRQOFF:
        return irqoff_read(c->value, &c->result, &c->addr, &c->eoi_addr);

    case _COST_CALIB_IRQOFF_RESET:
        irqoff_reset();
        return EOK;

    case _COST_CALIB_STAMP_ARM:
        return irq_stamp_arm(c->value);

    case _COST_CALIB_STAMP_READ: {
        struct _irq_stamp s;
        int r = irq_stamp_next(&s);

        if (r != EOK)
            return r;
        return user_slice_put(act, (void *) (uintptr_t) c->addr, &s, sizeof s);
    }

    default:
        return EINVAL;
    }
}
