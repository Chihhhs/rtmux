# Parameter values and where they come from (R0+i, Milk-V Duo 256M)

The owner of Task M has confirmed the values of the last section. They are in
`params.tsv`, which is generated from `scripts/wcet/paths.toml`. `pa_blocks` has no
value yet. To confirm a value is to accept it as an assumption; it proves nothing.

*Enforced* means that code or configuration keeps the value from being
exceeded. *Assumption* means that it was read from the programs of the image and
that nothing stops it from being wrong.

## Overview

| Parameter | L0 | L1 | L2 | Status |
| --- | --- | --- | --- | --- |
| `threads` | 86 | 86 | 84 | assumption |
| `thread_slots` | 93 | 93 | 93 | follows from `threads` |
| `timers_armed` | 3 | 3 | 3 | assumption |
| `send_queue` | 1 | 1 | 257 | assumption; the 256 are set by the fixture |
| `robust_held` | 2 | 2 | 2 | assumption |
| `irq.tick.*` | see below | same | same | rate enforced, clock rate from a document |
| `irq.timer.*` | see below | same | same | follows from `timers_armed` and the shortest wait (A-TIMER-SPACING) |
| `irq.gpio.*` | no source | no source | no source | enforced by the fixture |
| `horizon` | 1000000000 | same | same | choice, not a fact |
| `pa_blocks` | **none** | **none** | **none** | to be read from a boot log; only lock class PA needs it |

L0 is the fixture and the servers, L1 adds a spinner at the lowest priority, L2
(`chan` only) adds 256 queued notifications. Parameters are per load and not per
path, so each value is the largest over the paths of that load.

## Are the bounds finite?

That depends on the costs, which nobody has measured. The sum over the ticks converges only
while the ticks cost less than the time between them. The table has the largest cost of a cache
event, in cycles, at which it still does, when every instruction costs 1 cycle. These are
**made-up costs**: the table is a property of the code and of the model, not of the board.

| Cost of an event | L0, pessimistic | L0, all rules of `fetch.py` | L2, pessimistic | L2, all rules |
| --- | --- | --- | --- | --- |
| miss = walk, no dirty victim | 2.5 | 8.3 | 2.1 | 7.1 |
| miss = dirty victim = walk | 2.1 | 5.6 | 1.8 | 4.8 |
| miss = dirty victim, walk three times that | 1.1 | 3.4 | 1.0 | 2.9 |
| miss only | 5.0 | 16.2 | 4.3 | 14.0 |

All rules means a 32 KB, 2-way FIFO instruction cache, `fetch_ahead_lines` 1,
`fetch_stray_lines` 0 and `yes` for the other properties of `cache-model.tsv`, which is an
assumption for the table and not known of the board. In the second row, L0, `icache_blocking`
unknown gives 5.62 in place of 5.68 and `time_untrapped` unknown 4.1: if reading `time` traps to
the firmware, each of the many reads in a tick can empty the cache.

- **A miss to DRAM is likely to cost more than any of these.** Then no stage of M2 or M4 has a
  finite bound, and `ipath.py` says so (`-none`, the horizon is passed). That is a result.
- With all rules, 94 % of the misses that are left in a tick without work are data accesses
  (30,000 of 32,000). Each is charged a miss, as its address is not known to the analysis.
- **M2 stays `-part`** in any case: windows with interrupts off are open, and the rest of a
  kernel call that the edge interrupted has no row. Only `rt` of M4 can be a whole bound.

What is left is mostly `kernel_exit`: each one is charged for all its restarts, for
up to `2 * timers_armed` expiries with all timers due in each, and for the settle of
two servers.

## threads

The most threads that exist. The kernel sets no limit.

| Who | Threads | Source |
| --- | --- | --- |
| idle thread of the one hart | 1 | `CONFIG_PROCESSORS_MAX=1` |
| roottask: main, message copier, heartbeat, console watcher | 4 | `servers/roottask/sys/main.c:128`, `main.c:325`, `path/devtext.c:819` |
| roottask: message pool | 75 | `ROOT_POOL_THREADS`, `servers/roottask/include/root-mutex.h:50`, `sys/message.c:89` |
| shell that runs `userland/init` | 1 | `userland/init:871-900` |
| logger, virtio-mmio (`chan-load` only) | 2 | `userland/init:879-882`; one thread each, `servers/logger/main.c:154` only with a log file |
| `chan-load`, path `ist` | 3 | main and two threads, `chan-load.c:237-239` |
| `chan-load`, path `chan` | 2, L2: 1 | `chan-load.c:237`: no receiver thread with a depth |
| `ipc-roundtrip` (M4) | 2, L1: 3 | server and client process, `ipc-roundtrip.c:2153`; spinner, `ipc-roundtrip.c:2151` |

- L0 and L1: 1 + 4 + 75 + 1 + 2 + 3 = **86** (path `ist`; M4 has 83 and 84). In
  `chan-load` the driver thread is the spinner, so L1 adds none.
- L2: 1 + 4 + 75 + 1 + 2 + 1 = **84**.

Assumption. 75 is not a strict limit: a thread that reserves another one raises it
for that time (`lib/libc/dispatch/_thread-pool-thread.c:48`, `:180`). The value also
leaves out the workers of `sync()` (`servers/roottask/sys/sync.c:255`) and holds
only for the single-fixture modes of `userland/init`. It is far above what is
likely: the pool keeps 3 to 10 threads (`sys/message.c:86-88`).

## thread_slots

The length of the longest thread vector of a process that owns a channel. That is
roottask with 79 threads. `vector_grow_size` (`kernel/object/vector.c:226-238`)
starts at 8 and adds `(n + 4) / 4`: 8, 11, 14, 18, 23, 29, 37, 47, 59, 74, **93**.
The growth rule is enforced; the 79 threads are the assumption above. The vectors
of the fixtures have 8 entries.

## timers_armed

| Timer | Source |
| --- | --- |
| heartbeat, sleeps 5 s | `servers/roottask/sys/main.c:81` |
| console watcher, waits 50 ms, or 10 ms while a poller is armed | `servers/roottask/path/devtext.c:212-213`, `:231` |
| a blocked console read, sleeps 10 ms, or less before a termios deadline | `servers/roottask/path/devtext.c:336-340` |

**3**, an assumption: no other thread is in a wait with a timeout. Roottask makes two
more timers, for exits that fail (`proc/exit.c:240`) and for stale files
(`mem/vm-fd.c:1542`). Neither is started in a measured run (A-TIMER-WAITS in
`loops.md`). The fixtures arm none. The kernel sets no limit.

## send_queue

- L2: **257**. The fixture queues 256 notifications with distinct values, so they
  are not merged (`chan-load.c:134-137`; the 256 is `--depth=256`,
  `scripts/milkv-duo/matrix.py:90`), and the measured one is added. One edge is
  outstanding at a time (`chan-load.c:28`).
- L0, L1: **1**, the measured notification. `ist` has no channel.

Assumption: nobody else sends to the channel of the fixture, and no longer queue of
another channel is walked on a measured path. Roottask's channel has no limit.

## robust_held

**2**, an assumption. The fixtures hold none. Roottask has two robust mutexes that
inherit priority, `text_mutex` and `text_out_mutex`
(`servers/roottask/path/devtext.c:803-804`). The kernel sets no limit.

## irq.tick and irq.timer

Two sources, so that a tick without work is not charged for a timer.

| Field | `irq.tick` | `irq.timer` |
| --- | --- | --- |
| counts | ticks with no timer due | timers that fire |
| `spacing` | 1000000 | 3333333 |
| `burst` | 1 | 3 |
| `cost` | `@quiet-vector+@quiet-handler+@quiet-exit` | `@tick-vector+@tick-handler+@tick-exit` |
| `delays` | `trap,service,wake,rt` | `trap,service,wake,rt` |

**irq.tick.** `CONFIG_TIMER_HZ=1000` and 1 GHz (`docs/milkv-duo.md:4`).
`arch_timer_program_next` (`arch/riscv/cpu-misc.c:814-831`) sets the next interrupt one
tick ahead, or earlier when a timer is due earlier. So an interrupt that comes early
belongs to a timer, and any other one is a whole tick after the one before. 1 more
can be pending.

**irq.timer.** A timer that has fired is armed again by its thread and is not due within
the next 10 ms. So at most `timers_armed` fire in each 10 ms, which burst `timers_armed`
and spacing 10 ms / `timers_armed` cover, however long the window is.

The 10 ms are an assumption, **A-TIMER-SPACING**, and not a property of the code. The
heartbeat (5 s) and the console watcher (10 or 50 ms) always keep them. A blocked console
read does not: it sleeps less when its termios deadline is nearer
(`servers/roottask/path/devtext.c:336-338`). For the measured loads:

- Only a line that is not canonical and has VTIME set gives a read a deadline
  (`lib/libc/ioserv/tty-ldisc.c:127-145`). The console starts canonical with VTIME 0
  (`path/devtext.c:805`, `internal/include/sys/ioserv-tty.h:28-46`).
- In the image only `vi` sets another VTIME (`userland/utils/vi.c:504`). The measurement
  modes do not start it (`userland/init:873-900`).
- Nobody reads the console between the samples: the shell waits for the fixture, and the
  fixtures read nothing.

`params.tsv` names the ID beside the burst and the spacing, and `ipath.py` lists it for
every bound that this source delays.

**Why the two cover every tick.**

- A tick that finds no timer due is one of `irq.tick`.
- A tick that finds k timers due is charged k times. The charge for an expiry and the
  exit after it is a part that does not depend on k, and a part for each timer. k
  times both parts is no less than the first part and k times the second.
- A tick inside the kernel only sets the timer again (`arch/riscv/trap-handler.c:713-719`),
  which is less than either charge. If a timer is overdue then, `clock_catch_up` fires
  it at the exit. That is in the exit of path `tick`, and once more in every exit
  on the measured path itself.

Assumptions: the backlog interval of 100 us (`cpu-misc.c:783`, `:829`) is not used, which
needs more than 50 timers due at once; rounding a deadline does not cause a second early
interrupt. The clock rate was not measured.

## irq.gpio

**No source, so no rows.** The only edge in a window is the measured one: the driver
fires the next one 50 to 150 us after the last was handled (`chan-load.c:28-29`,
`:254-262`), and the falling edge does not interrupt
(`tests/userland/rt-latency/irq-source.h:61-71`). M4 uses no GPIO. This covers the
pin of the fixture; that no other device interrupts is an assumption, which the
interrupt counters of a run can confirm.

## horizon

**1000000000** cycles (1 s). A choice: `ipath.py` stops when a bound passes it, and a
bound below it does not depend on it.

## exit_passes: a bound in place of the parameter

`kernel_exit` has no counter, but each of its nine restarts uses up something, and little
of that can come back before a thread runs again. So no value is needed, and no change
of the kernel either. T is `timers_armed`.

| Restart (`arch/riscv/exit.c`) | Condition | How often |
| --- | --- | --- |
| `:218` settle on an idle hart | no active thread and a server on the list | never (A-BUSY) |
| `:243` dead thread | the active thread is dead or has no process | never (A-NO-TEARDOWN) |
| `:274` timer drain | `timer_ops_delayed`, and the thread changed in the drain | never: only a queue retired by a new clock period sets it (A-CLOCKPERIOD) |
| `:294` pending priority | `resched` changed the thread | a switch |
| `:332` special return | the thread has a special-return flag | T + 5, see below |
| `:342` settle | a server on the list | once: nothing adds one before a thread runs (A-SETTLE) |
| `:362` cancel | `RTMUX_ATF_CANCEL` | never (A-NO-TEARDOWN) |
| `:375` flag to reschedule | `resched` changed the thread, **or** the thread has a special-return flag | a switch; the second part never, see below |
| `:379` other flags | a flag that is not one of the three | never: there are only three (`kernel/include/core/macros.h:722-728`) |

*Switches: at most T + 3.* `resched` picks the first ready thread, so another change needs
a new cause: the state at the entry (1), the priorities changed by the settle (1), the
measured interrupt (1), or a timer that wakes a thread. A timer fires once, and only its
thread can arm it again, which cannot run before `kernel_exit` is done: T in all.

*Restart at `:375` without a switch.* The special-return flags were clear at `:330` in the
same pass. So one must have been set on the running thread since, and nothing does that:

- `resched` itself sets one only when the process is past its limit of processor time
  (`kernel/sched/dispatch.c:3189-3203`, through `deliver_fault`). No process has such a
  limit: **A-NO-CPULIMIT**.
- A kill, a stop or a cancel sets one: A-NO-TEARDOWN.
- The other flags are set for a thread that waits, or by a kernel call of the thread
  itself (`kernel/ipc/notification.c:213`, `kernel/ipc/fastmsg.c:3430`,
  `kernel/time/timer-core.c:1237`, `kernel/sync/wait.c:2392`,
  `kernel/thread/lifecycle.c:1786`). The running thread does neither here.
- An interrupt in this stretch is a tick, which only sets the timer again, or the measured
  one, which wakes a thread that waits.

*Special returns: at most T + 5.* One for the thread at the entry and for each one switched
to (A-SPECRET), T + 4. One more because `specialret` gives up before its work is done
when a higher priority became pending (`SPECRET_PREEMPT`, `kernel/thread/special-return.c:43`).
Only the measured interrupt can raise one between `:284` and there.

*Sum.* (T + 3) + (T + 5) + 1 = 2T + 9 restarts. The bound in the tables is
**2 * `timers_armed` + 12**. It was found with a coarser count and is kept, as it is larger.
How long the exit takes, or how many ticks arrive in it, does not enter: a tick in the
kernel only sets the timer again.

*Calls*, in one `kernel_exit`:

| Call | Needed | In the tables |
| --- | --- | --- |
| `resched` at `:291` | T + 2: each uses up a pending priority, of the entry, a timer or the measured interrupt | T + 5 |
| `resched` at `:368` | T + 4: each switches, or is the last | T + 5 |
| `specialret` | T + 5 | T + 6 |
| `thread_prio_run_deferred` | 1 | 1 |
| `clock_catch_up` | 2T: it needs a tick that met an overdue timer and fires that timer; one more tick can meet the same timer before it is fired | 2T |

The argument rests on the assumptions named and on one measured interrupt in a window. It
is for one hart, where no other one sends flags.

*Not covered by any row.* After a `resched` at `:368` that changes nothing, the loop ends with
interrupts on (`:347`, `:382`), until `__kernel_restore` turns them off
(`arch/riscv/entry.S:40`). An interrupt in that stretch wakes its thread and sets the flag
to reschedule, but nothing looks at it again before the return. From reading the code, the
thread then waits for the next interrupt or kernel call, up to one tick. This was not
tried on the board. It belongs to the open segment `W_kcall`, which has to include it.

## No defensible value

- **`pa_blocks`** (only for lock class PA, not for M2 or M4): the number in the line
  `pa_init: %u sysram blocks` at boot (`kernel/ext/pa.c:313`). No boot log of the
  board is in the repository.
  Only the `irqoff` rows of class PA depend on it. Without the value these have no bound
  (`irqoff-none`), and nothing else is affected, apart from `W_off`, which is the largest of all
  classes.

## As rows of params.tsv

Confirmed by the owner of Task M; `pa_blocks` is missing on purpose.

```tsv
load	name	value
L0	threads	86
L1	threads	86
L2	threads	84
*	thread_slots	93
*	timers_armed	3
L0	send_queue	1
L1	send_queue	1
L2	send_queue	257
*	robust_held	2
*	horizon	1000000000
*	irq.tick.burst	1
*	irq.tick.spacing	1000000
*	irq.tick.cost	@quiet-vector+@quiet-handler+@quiet-exit
*	irq.tick.delays	trap,service,wake,rt
*	irq.timer.burst	3
*	irq.timer.spacing	3333333
*	irq.timer.cost	@tick-vector+@tick-handler+@tick-exit
*	irq.timer.delays	trap,service,wake,rt
```
