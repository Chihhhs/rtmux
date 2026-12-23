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

    init_cpu_stamp();
}

/* One trap vector with cause-based dispatch: no interrupt code to generate. */
void cpu_interrupt_init(unsigned num_levels)
{
    (void) num_levels;
}
