/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <startup.h>
#include <cpu-inline.h>
#include <sbi.h>

extern void __strap_entry(void);
extern char boot_command_line_orig[];

/* True if a command-line token starts with key; with exact, equals it. */
static bool cmdline_has(const char *key, bool exact)
{
    const char *p = boot_command_line_orig;
    size_t n = strlen(key);

    while (*p) {
        while (*p == ' ')
            p++;
        if (!strncmp(p, key, n) && (!exact || !p[n] || p[n] == ' '))
            return true;
        while (*p && *p != ' ')
            p++;
    }
    return false;
}

/* The rtmux.icount= token (scripts/emu.sh instruction-count clock). */
static bool cmdline_has_icount(void)
{
    return cmdline_has("rtmux.icount=", false);
}

int cpu_stamp_cycles;
uint64_t cpu_stamp_rate;

/* T-Head C9xx. SXSTATUS mirrors MXSTATUS; the bit position is that of openc906
 * aq_cp0_ext_csr.v and its user manual. SHINT reads as zero on that core, so
 * MHINT comes from the firmware.
 */
#define THEAD_VENDOR_ID 0x5b7UL
#define SXSTATUS_CLINTEE (1UL << 17)

/* Vendor SBI extension of scripts/milkv-duo/opensbi/. Each call returns the
 * CSR as it reads after the call.
 */
#define SBI_EXT_C906 0x09C906A0UL
#define SBI_C906_SET_PREFETCH 0
#define SBI_C906_SET_CLINTEE 1
#define SBI_C906_GET_MHINT 2

/* An SBI call whose value (a1) matters; returns the error (a0). */
static long sbi_call_value(unsigned long ext,
                           unsigned long fid,
                           unsigned long arg,
                           unsigned long *value)
{
    register unsigned long a0 __asm__("a0") = arg;
    register unsigned long a1 __asm__("a1") = 0;
    register unsigned long a6 __asm__("a6") = fid;
    register unsigned long a7 __asm__("a7") = ext;

    __asm__ volatile("ecall"
                     : "+r"(a0), "+r"(a1)
                     : "r"(a6), "r"(a7)
                     : "memory");
    *value = a1;
    return (long) a0;
}

/* Firmware knobs of the bounded runs, then what the core reports. A firmware
 * without the extension prints mhint=unknown, which no gate accepts.
 */
static void init_c906(void)
{
    unsigned long sx, v;
    long err;

    if (sbi_call_value(SBI_EXT_BASE, SBI_EXT_BASE_GET_MVENDORID, 0, &v) ||
        v != THEAD_VENDOR_ID)
        return;
    if (cmdline_has("rtmux.noprefetch=1", true)) {
        err = sbi_call_value(SBI_EXT_C906, SBI_C906_SET_PREFETCH, 0, &v);
        if (err)
            kprintf("c906: set_prefetch failed (sbi error %ld)\n", err);
    }
    if (cmdline_has("rtmux.noclintee=1", true)) {
        err = sbi_call_value(SBI_EXT_C906, SBI_C906_SET_CLINTEE, 0, &v);
        if (err)
            kprintf("c906: set_clintee failed (sbi error %ld)\n", err);
    }
    __asm__ volatile("csrr %0, 0x5c0" : "=r"(sx)); /* sxstatus */
    err = sbi_call_value(SBI_EXT_C906, SBI_C906_GET_MHINT, 0, &v);
    if (err)
        kprintf("sxstatus=%lx clintee=%d mhint=unknown\n", sx,
                (sx & SXSTATUS_CLINTEE) ? 1 : 0);
    else
        kprintf("sxstatus=%lx clintee=%d mhint=%lx\n", sx,
                (sx & SXSTATUS_CLINTEE) ? 1 : 0, v);
}

/* Pick the cpu_stamp() counter and measure its rate over 10 ms of time. */
static void init_cpu_stamp(void)
{
    uint64_t hz = kopt.timebase_freq;
    uint64_t t0, t1, c0, c1;

    cpu_stamp_rate = hz;
    if (cmdline_has("rtmux.cycles=1", true)) {
        t0 = r_time();
        __asm__ volatile("rdcycle %0" : "=r"(c0));
        do
            t1 = r_time();
        while (t1 - t0 < hz / 100);
        __asm__ volatile("rdcycle %0" : "=r"(c1));
        cpu_stamp_rate = (c1 - c0) * hz / (t1 - t0);
        cpu_stamp_cycles = 1;
    }
    kprintf("trace_clock: unit=%s rate=%lu\n",
            cpu_stamp_cycles ? "cycle" : "time",
            (unsigned long) cpu_stamp_rate);
}

void init_traps(void)
{
    w_stvec((uint64_t) __strap_entry);
}

/* From kernel_init(), on the boot CPU, after all other init. */
void init_cpu(void)
{
    uint32_t scounteren;

    w_sie(r_sie() | SIE_SSIE);

    /* The S-mode process loader touches PTE_U pages. */
    w_sstatus(r_sstatus() | SSTATUS_SUM);

    /* U-mode may read rdtime (TM) so a probe can time sub-tick operations: a
     * deliberate, documented side channel (docs/rt-budgets.md), kept to TM
     * alone; CY stays trapped. The instruction-count boot also exposes
     * instret (IR), on the boot hart only, so that mode is one-hart. Needs
     * mcounteren delegation, which OpenSBI does.
     *
     * The board measurement boots add CY and IR (rtmux.cycles=1) and
     * HPM3..HPM5 (rtmux.hpm=1); neither is on by default.
     */
    scounteren = cmdline_has_icount() ? 0x6 : 0x2;
    if (cmdline_has("rtmux.cycles=1", true))
        scounteren |= 0x5;
    if (cmdline_has("rtmux.hpm=1", true))
        scounteren |= 0x38;
    w_scounteren(scounteren);
    kprintf("scounteren=%x\n", scounteren);

    init_c906();
    init_cpu_stamp();
}

/* One trap vector with cause-based dispatch: no interrupt code to generate. */
void cpu_interrupt_init(unsigned num_levels)
{
    (void) num_levels;
}
