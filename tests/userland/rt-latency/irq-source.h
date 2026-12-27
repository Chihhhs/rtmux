/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* irq-source.h - the interrupt of metric M2: a GPIO output wired to an input of
 * the same DesignWare bank, or with --rtc the goldfish RTC of QEMU virt, whose
 * alarm in the past raises its line at once. The RTC only shows that a fixture
 * is correct; its numbers mean nothing.
 *
 * run.sh passes --in, --out, --base and --irq from wiring.tsv.
 */

#ifndef RT_LATENCY_IRQ_SOURCE_H
#define RT_LATENCY_IRQ_SOURCE_H

#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/rtmux-core.h>
#include <sys/virtio-mmio-msg.h>

#include <arch/plic-vector.h>

struct irq_source {
    int rtc, in, out, irq;
    unsigned long base;
    int vector;
    volatile unsigned char *dev;
    uint32_t in_mask, out_mask;
    uint32_t dr_high; /* the output store of irq_source_fire, ready made */
};

#define SRC_REG(s, off) (*(volatile uint32_t *) ((s)->dev + (off)))
#define SRC_FENCE() __asm__ volatile("fence iorw, iorw" ::: "memory")

/* 1 when a is one of the source's arguments. */
static inline int irq_source_arg(struct irq_source *s, const char *a)
{
    if (!strcmp(a, "--rtc"))
        s->rtc = 1;
    else if (!strncmp(a, "--in=", 5))
        s->in = atoi(a + 5);
    else if (!strncmp(a, "--out=", 6))
        s->out = atoi(a + 6);
    else if (!strncmp(a, "--base=", 7))
        s->base = strtoul(a + 7, NULL, 0);
    else if (!strncmp(a, "--irq=", 6))
        s->irq = atoi(a + 6);
    else
        return 0;
    return 1;
}

/* Lower the line and acknowledge the device; the next fire raises it again. */
static inline void irq_source_clear(struct irq_source *s)
{
    if (s->rtc) {
        SRC_REG(s, 0x1c) = 1;
    } else {
        SRC_REG(s, 0x4c) = s->in_mask;
        /* The falling edge does not interrupt; it arms the next rising one. */
        SRC_REG(s, 0x00) = s->dr_high & ~s->out_mask;
    }
    SRC_FENCE();
}

static inline void irq_source_fire(struct irq_source *s)
{
    SRC_REG(s, s->rtc ? 0x08 : 0x00) = s->dr_high;
    SRC_FENCE();
}

/* 0, 1 on failure, 3 when the machine has no such device. */
static inline int irq_source_open(struct irq_source *s, const char *tag)
{
    struct rtmux_resource_handle h;
    int rc;

    if (!s->rtc && (s->in < 0 || s->in > 31 || s->out < 0 || s->out > 31 ||
                    s->in == s->out || !s->base || s->irq <= 0)) {
        printf("%s: FAIL needs --in, --out, --base and --irq\n", tag);
        return 1;
    }
    rc = s->rtc ? rtmux_delegate_device(RTMUX_DEVICE_GOLDFISH_RTC, 0x1000,
                                        RTMUX_DELEGATE_ANY_BASE, &h)
                : rtmux_delegate_device(RTMUX_DEVICE_DW_GPIO, 0x1000, s->base,
                                        &h);
    if (rc == ENODEV) {
        printf("%s: UNSUPPORTED no such device\n", tag);
        return 3;
    }
    if (rc != EOK) {
        printf("%s: FAIL delegate: %s\n", tag, strerror(rc));
        return 1;
    }
    if (!s->rtc && h.irq_vector != s->irq) {
        printf("%s: FAIL the device has irq %d, wiring.tsv says %d\n", tag,
               h.irq_vector, s->irq);
        return 1;
    }
    s->vector = PLIC_VECTOR_BASE + h.irq_vector;
    s->dev = mmap(0, 0x1000, PROT_READ | PROT_WRITE | PROT_NOCACHE,
                  MAP_PHYS | MAP_SHARED, NOFD, (off_t) h.base);
    if (s->dev == MAP_FAILED || thread_ctl(RTMUX_TCTL_IO, 0) == -1) {
        printf("%s: FAIL map or I/O privilege: %s\n", tag, strerror(errno));
        return 1;
    }
    if (s->rtc) {
        s->dr_high = 1;
        SRC_REG(s, 0x14) = 1;
        SRC_REG(s, 0x1c) = 1;
        SRC_REG(s, 0x0c) = 0;
        SRC_REG(s, 0x10) = 1;
        return 0;
    }
    s->in_mask = 1U << s->in;
    s->out_mask = 1U << s->out;
    SRC_REG(s, 0x34) |= s->in_mask;
    SRC_REG(s, 0x00) &= ~s->out_mask;
    SRC_REG(s, 0x04) = (SRC_REG(s, 0x04) | s->out_mask) & ~s->in_mask;
    SRC_REG(s, 0x48) &= ~s->in_mask; /* no debounce */
    SRC_REG(s, 0x38) |= s->in_mask;  /* edge */
    SRC_REG(s, 0x3c) |= s->in_mask;  /* rising */
    SRC_REG(s, 0x30) |= s->in_mask;
    SRC_REG(s, 0x4c) = s->in_mask;
    SRC_REG(s, 0x34) &= ~s->in_mask;
    s->dr_high = SRC_REG(s, 0x00) | s->out_mask;
    SRC_FENCE();
    return 0;
}

#endif
