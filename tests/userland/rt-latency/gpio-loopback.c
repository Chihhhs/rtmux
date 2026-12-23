/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* gpio-loopback - one DesignWare GPIO output pin wired to one input pin of the
 * same bank (task C).
 *
 * Default: one rising edge at a time, taken by a thread attached to the input's
 * interrupt. --poll: the kernel stores the edge and polls the PLIC pending bit
 * with interrupts off (RTMUX_TCTL_COST_CALIB), which needs an instrumented
 * kernel. --rtc runs the --poll path on the goldfish RTC of QEMU virt, whose
 * alarm in the past raises its line at once; it checks the kernel request and
 * its numbers mean nothing.
 *
 * The pin mux is set and read back by run.sh in U-Boot, since this process owns
 * only the GPIO page.
 *
 * Exit status: 0 done, 1 failed, 3 not possible on this machine or kernel.
 */

#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/rtmux-core.h>
#include <sys/virtio-mmio-msg.h>
#include <time.h>

#include <arch/plic-vector.h>

#define GPIO_SWPORTA_DR 0x00
#define GPIO_SWPORTA_DDR 0x04
#define GPIO_INTEN 0x30
#define GPIO_INTMASK 0x34
#define GPIO_INTTYPE_LEVEL 0x38 /* 1: edge */
#define GPIO_INT_POLARITY 0x3c  /* 1: rising or high */
#define GPIO_INTSTATUS 0x40
#define GPIO_DEBOUNCE 0x48
#define GPIO_PORTA_EOI 0x4c
#define GPIO_EXT_PORTA 0x50

#define RTC_ALARM_LOW 0x08
#define RTC_ALARM_HIGH 0x0c
#define RTC_IRQ_ENABLED 0x10
#define RTC_CLEAR_INTERRUPT 0x1c

#define EDGE_TIMEOUT_NS 100000000ULL
#define QUIET_NS 100000000ULL

static volatile unsigned char *dev;
static uint32_t out_mask, in_mask;

static uint32_t rd(unsigned off)
{
    return *(volatile uint32_t *) (dev + off);
}

static void wr(unsigned off, uint32_t v)
{
    *(volatile uint32_t *) (dev + off) = v;
    __asm__ volatile("fence iorw, iorw" ::: "memory");
}

static void set(unsigned off, uint32_t mask, int on)
{
    wr(off, on ? rd(off) | mask : rd(off) & ~mask);
}

/* Drive the output and wait until the input follows; 0 if it does. */
static int drive(int level)
{
    set(GPIO_SWPORTA_DR, out_mask, level);
    for (int i = 0; i < 100000; i++)
        if (!(rd(GPIO_EXT_PORTA) & in_mask) == !level)
            return 0;
    return -1;
}

static int gpio_setup(void)
{
    set(GPIO_INTEN, in_mask, 0);
    set(GPIO_SWPORTA_DDR, in_mask, 0);
    set(GPIO_SWPORTA_DR, out_mask, 0);
    set(GPIO_SWPORTA_DDR, out_mask, 1);
    if (drive(1) || drive(0)) {
        printf(
            "gpio-loopback: FAIL the input does not follow the output "
            "(wire or pin mux)\n");
        return -1;
    }
    set(GPIO_DEBOUNCE, in_mask, 0);
    set(GPIO_INTTYPE_LEVEL, in_mask, 1);
    set(GPIO_INT_POLARITY, in_mask, 1);
    wr(GPIO_PORTA_EOI, in_mask);
    set(GPIO_INTMASK, in_mask, 0);
    set(GPIO_INTEN, in_mask, 1);
    return 0;
}

/* 1 an interrupt, 0 none within ns, -1 error. */
static int wait_irq(uint64_t ns)
{
    if (__timer_timeout(CLOCK_MONOTONIC, RTMUX_TIMEOUT_INTR, NULL, &ns, NULL) ==
        -1)
        return -1;
    if (interrupt_wait(0, NULL) != -1)
        return 1;
    return errno == ETIMEDOUT ? 0 : -1;
}

/* Every wake is one PLIC claim, since the claim masks the source until the
 * unmask below completes it, and the next edge is delivered only after that
 * completion. The quiet wait at the end catches an extra delivery.
 */
static int edges(int vector, unsigned count)
{
    unsigned claims = 0, handled = 0, unexpected = 0, timeouts = 0;
    int id = interrupt_attach_thread(vector, 0), r;

    if (id == -1) {
        printf("gpio-loopback: FAIL attach vector %d: %s\n", vector,
               strerror(errno));
        return -1;
    }
    for (unsigned i = 0; i < count; i++) {
        set(GPIO_SWPORTA_DR, out_mask, 1);
        r = wait_irq(EDGE_TIMEOUT_NS);
        if (r < 0)
            goto err;
        if (r == 0) {
            timeouts++;
        } else {
            claims++;
            if (rd(GPIO_INTSTATUS) & in_mask)
                handled++;
            else
                unexpected++;
        }
        /* The falling edge is not selected, so it raises nothing. */
        if (drive(0)) {
            printf("gpio-loopback: FAIL the input stays high\n");
            return -1;
        }
        wr(GPIO_PORTA_EOI, in_mask);
        if (r && __interrupt_unmask(vector, id) == -1)
            goto err;
    }
    r = wait_irq(QUIET_NS);
    if (r < 0)
        goto err;
    unexpected += (unsigned) r;
    set(GPIO_INTEN, in_mask, 0);
    (void) interrupt_detach(id);
    printf(
        "gpio-loopback: edges=%u claims=%u completions=%u handled=%u "
        "unexpected=%u timeouts=%u\n",
        count, claims, claims, handled, unexpected, timeouts);
    return claims == count && handled == count && !unexpected && !timeouts ? 0
                                                                           : -1;
err:
    printf("gpio-loopback: FAIL interrupt wait or unmask: %s\n",
           strerror(errno));
    return -1;
}

static int poll_spans(int irq, unsigned count, int rtc)
{
    struct _cost_calib c = {
        .op = _COST_CALIB_PENDING,
        .irq = (uint32_t) irq,
        .addr = (uintptr_t) dev + (rtc ? RTC_ALARM_LOW : GPIO_SWPORTA_DR),
        .eoi_addr =
            (uintptr_t) dev + (rtc ? RTC_CLEAR_INTERRUPT : GPIO_PORTA_EOI),
        .value = rtc ? 1 : rd(GPIO_SWPORTA_DR) | out_mask,
        .eoi_value = rtc ? 1 : in_mask,
    };
    uint64_t min = UINT64_MAX, max = 0, sum = 0;
    unsigned done = 0, left = 0;

    for (; done < count; done++) {
        if (thread_ctl(RTMUX_TCTL_COST_CALIB, &c) == -1) {
            if (errno == EINVAL && done == 0) {
                printf(
                    "gpio-loopback: UNSUPPORTED kernel without "
                    "CONFIG_INSTRUMENTATION\n");
                return 3;
            }
            printf("gpio-loopback: FAIL span %u: %s\n", done, strerror(errno));
            break;
        }
        left += c.pending_after;
        sum += c.result;
        if (c.result < min)
            min = c.result;
        if (c.result > max)
            max = c.result;
        if (!rtc && drive(0)) {
            printf("gpio-loopback: FAIL the input stays high\n");
            break;
        }
    }
    printf(
        "gpio-loopback: poll spans=%u left_pending=%u min=%llu mean=%llu "
        "max=%llu\n",
        done, left, (unsigned long long) (done ? min : 0),
        (unsigned long long) (done ? sum / done : 0), (unsigned long long) max);
    return done == count && !left ? 0 : 1;
}

int main(int argc, char **argv)
{
    struct rtmux_resource_handle h;
    unsigned long base = 0;
    unsigned count = 0;
    int in = -1, out = -1, irq = -1, poll = 0, rtc = 0, rc;

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];

        if (!strcmp(a, "--poll"))
            poll = 1;
        else if (!strcmp(a, "--rtc"))
            poll = rtc = 1;
        else if (!strncmp(a, "--in=", 5))
            in = atoi(a + 5);
        else if (!strncmp(a, "--out=", 6))
            out = atoi(a + 6);
        else if (!strncmp(a, "--base=", 7))
            base = strtoul(a + 7, NULL, 0);
        else if (!strncmp(a, "--irq=", 6))
            irq = atoi(a + 6);
        else if (!strncmp(a, "--count=", 8))
            count = (unsigned) atoi(a + 8);
        else {
            printf("gpio-loopback: unknown argument %s\n", a);
            return 2;
        }
    }
    if (!count)
        count = poll ? 100000 : 10000;
    if (!rtc && (in < 0 || in > 31 || out < 0 || out > 31 || in == out ||
                 !base || irq <= 0)) {
        printf("gpio-loopback: needs --in, --out, --base and --irq\n");
        return 2;
    }
    if (rtc)
        rc = rtmux_delegate_device(RTMUX_DEVICE_GOLDFISH_RTC, 0x1000,
                                   RTMUX_DELEGATE_ANY_BASE, &h);
    else
        rc = rtmux_delegate_device(RTMUX_DEVICE_DW_GPIO, 0x1000, base, &h);
    if (rc == ENODEV) {
        printf("gpio-loopback: UNSUPPORTED no such device\n");
        return 3;
    }
    if (rc != EOK) {
        printf("gpio-loopback: FAIL delegate: %s\n", strerror(rc));
        return 1;
    }
    printf("gpio-loopback: delegated %#lx irq %d\n", (unsigned long) h.base,
           h.irq_vector);
    if (!rtc && h.irq_vector != irq) {
        printf("gpio-loopback: FAIL wiring.tsv says irq %d\n", irq);
        return 1;
    }
    dev = mmap(0, 0x1000, PROT_READ | PROT_WRITE | PROT_NOCACHE,
               MAP_PHYS | MAP_SHARED, NOFD, (off_t) h.base);
    if (dev == MAP_FAILED) {
        printf("gpio-loopback: FAIL mmap: %s\n", strerror(errno));
        return 1;
    }
    if (rtc) {
        wr(RTC_IRQ_ENABLED, 1);
        wr(RTC_ALARM_HIGH, 0);
        return poll_spans(h.irq_vector, count, 1);
    }
    out_mask = 1U << out;
    in_mask = 1U << in;
    if (gpio_setup())
        return 1;
    if (poll)
        return poll_spans(h.irq_vector, count, 0);
    /* interrupt_attach_thread needs the I/O privilege. */
    if (thread_ctl(RTMUX_TCTL_IO, 0) == -1) {
        printf("gpio-loopback: FAIL RTMUX_TCTL_IO: %s\n", strerror(errno));
        return 1;
    }
    return edges(PLIC_VECTOR_BASE + h.irq_vector, count) ? 1 : 0;
}
