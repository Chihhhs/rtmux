# Readers of the published clock, for `CONFIG_TICKLESS_FULL`

An analysis for task Q. Line numbers are those of a158754. Nothing here is a
change, no option exists yet, and no number here is a measurement.

`qtp->nsec` is the time the boot hart last published. Today it is at most one
tick old on a busy hart, because a busy hart always programs `nsec_inc` or less
(`arch_timer_program_next`, `cpu-misc.c` lines 793 and 836). With the tick gone it is as old
as the last timer interrupt, which can be seconds. So each reader has to read
`arch_timer_now_ns()` or run only right after the clock was published.

## The readers the task names

| Reader | What it does with the time | Decision |
| --- | --- | --- |
| `timer-core.c` 143, `timer_wheel_now`, called at line 370 (`timer_insert`) | Asks whether the slot of a deadline was already passed by the expiry walk | **Keep.** The question is about the walk, and the walk's position comes from the same `qtp->nsec` (lines 581-595). A deadline between the published time and now hashes to a slot the next walk still visits. |
| `timer-core.c` 143, called at line 478 (`timer_rearm`) | Computes how far an interval timer is behind | **Change.** From `timer_expiry` the time is fresh. From `timer_activate_impl` (line 833) it is not: that path compares the deadline with the counter (line 828) and then measures the lag with the published time, so it can see no lag, skip no period and leave `overruns` short until the next expiry. Pass the caller's own "now" to `timer_rearm`. |
| `timer-core.c` 551, `timer_expiry` | The time to expire up to | **Keep.** Both callers publish first: `clock_catch_up` at line 56 before line 67, `clock_handler` at line 258 before line 277. State it as a precondition. |
| `timer-core.c` 1126, `timer_next` | Reads a time and TOD pair | **Nothing to do.** The function has no caller in the tree. Its use of the time is only to detect an update. |
| `clock.c` 123, `ksys_clock_time` | `nsec_tod_adjust = new - qtp->nsec` | **Change.** `snap_time` adds that adjustment to the counter, not to the published time, so the clock starts ahead of the value set by the age of `qtp->nsec`. See finding 2. |
| `message-core.c` 92, `keydata_draw` | One of five words mixed into a key | **Keep.** The value has no meaning as a time. The cycle counter and time base beside it (lines 90 and 91) still change on every draw. |
| `stall-detector.c` 284, `stall_detector_tick` | Age of the last heartbeat | **Change.** It runs before `clock_handler` publishes (line 117 against 258), so it sees the time of the interrupt before. The error is one tick now and one whole sleep then, against a limit of 15 s. The wait scan next to it (line 117 of that file) already reads the counter. |
| `cpu-misc.c` 760, `arch_timer_now_ns` | The value when `timer_scale` is not -9 | **Keep.** Not reached on RISC-V: `arch-init.c` line 328 always sets -9. The option should refuse another scale. |
| `cpu-misc.c` 859, `arch_timer_load` | The new base of the free-running clock | **Change.** See finding 1. |

## Readers the task does not name

| Reader | Decision |
| --- | --- |
| `clock-core.c` 54-58, `clock_catch_up` | **Keep.** It is the publication. |
| `clock-core.c` 97, 131, 258, 269, `clock_handler` | **Keep** as publication. The interval in `elapsed_nsec` is a different matter: finding 3. |
| `clock-core.c` 290-315, the report of an instrumented build | **Keep** the reads; they follow line 258. The report itself changes meaning: finding 6. |
| `print-syspage.c` 189 | **Keep.** Prints the page at boot. |

No program or library reads the published time through the system page:
`time-posix.c` line 82 uses the scale and rate only, and the tests and
`sysfs.c` use `cycles_per_sec` or `nsec_inc`.

## Findings for whoever codes Q

1. **Changing the tick period steps `CLOCK_MONOTONIC` back, already today.**
   `arch_timer_load` pairs the counter's present value with the published time,
   which is older. After the call the clock reads `qtp->nsec`, less than a read
   just before it, by the age of the last tick. Full tickless makes that age
   large. The base has to be `arch_timer_now_ns()` read before the new base is
   stored. The first call at boot is the exception: the base is still 0, 0, so
   the function would return the time since the counter started, not
   `qtp->nsec`, which is 0. This is from reading the code; no test shows it yet.

2. **Setting the time of day is off by the age of the last tick, already
   today.** After `clock_settime(T)` the clock reads `T` plus the age of
   `qtp->nsec`. `arch_timer_now_ns()` at line 123 repairs both cases. This too
   is from reading the code.

3. **The slice charge assumes a tick.** `clock_handler` charges the running
   thread the whole interval since the last interrupt, to `system_time` (line
   177) and to `rr_ticks` (lines 187-200). With a tick the error is below one
   tick. Without one, a thread switched in just before the interrupt pays for
   the thread before it. `running_time` and the sporadic budget do not have this
   fault: `sched_account_switch` (`dispatch.c` lines 483-545) charges from
   `pc_account_stamp` at every switch. That stamp is the per-hart
   last-accounted time the task asks for; the other two charges can move there.

4. **`timer_deadline_invalidate` relies on the tick.** Its comment says so
   (`timer-core.c` lines 217-221): it stores "none" because the boot hart wakes
   within `nsec_inc` anyway. Its one caller is `clock.c` line 128. Without the
   tick and without the 50 ms idle cap, a TOD timer would then never fire. The
   rebuild is `timer_recompute_deadline` under the wheel lock, then
   `timer_kick_boot_clock`.

5. **Two paths of `clock_handler` leave the comparator as line 111 programmed
   it, before the slice was charged.** They are the return at line 121 and the
   skipped expiry at line 276 (interrupt taken with `INKERNEL_NOW`). Today the
   next tick repairs both. Under the option the last reload has to come after
   the charge on every path, and a skipped expiry has to be retried: by
   `clock_boot_missed`, which `arch_timer_program_next` sets only when
   `in_kernel_context()` (lines 826-828), or by the backlog delta.

6. **The `[deadline]` and `[tickless]` lines come out only when a timer
   interrupt arrives** (line 290). They are the evidence for "every interrupt is
   a timer expiry". `stimer=N/s` divides by nothing: N is the count since the
   last report, and the report is no longer once a second. The check has to use
   the count and the time between two lines. The lines also do not say which
   owner caused an interrupt, only which one is next.

7. **The stall detector is an owner of its own** (`CLOCK_OWNER_STALL`, a scan
   every second). A 60 s run on an image with `CONFIG_STALL_DETECTOR` takes
   about 60 interrupts for it, and the limit of the task then cannot hold. The
   option is off in R0; it has to stay off in R3 and RA.
