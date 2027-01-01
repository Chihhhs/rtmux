# Proposed parameter values (R0+i, Milk-V Duo 256M)

Proposals for review. Nothing here is in `params.tsv`, and `ipath.py` gives no
bound until the owner of Task M has confirmed a value for every parameter.

*Enforced* means that code or configuration keeps the value from being
exceeded. *Assumption* means that it was read from the programs of the image and
that nothing stops it from being wrong.

## Overview

| Parameter | L0 | L1 | L2 | Status |
| --- | --- | --- | --- | --- |
| `threads` | 86 | 86 | 84 | assumption |
| `thread_slots` | 93 | 93 | 93 | follows from `threads` |
| `timers_armed` | 4 | 4 | 4 | assumption |
| `send_queue` | 1 | 1 | 257 | assumption; the 256 are set by the fixture |
| `robust_held` | 2 | 2 | 2 | assumption |
| `irq.timer.*` | see below | same | same | tick enforced, number of early ticks assumed |
| `irq.gpio.*` | no source | no source | no source | enforced by the fixture |
| `horizon` | 1000000000 | same | same | choice, not a fact |
| `exit_passes` | **none** | **none** | **none** | no defensible value |
| `pa_blocks` | **none** | **none** | **none** | to be read from a boot log |

L0 is the fixture and the servers, L1 adds a spinner at the lowest priority, L2
(`chan` only) adds 256 queued notifications. Parameters are per load and not per
path, so each value is the largest over the paths of that load.

## These values give no finite bound yet

A run with these values and placeholder costs stops at the horizon for every stage of
M2 and M4. What the tables charge for one tick is more than one tick period, so
the sum over the ticks never settles. It is so for much smaller values of
`threads` and `timers_armed`, too. The product comes from `timer_expiry`: queues, slots
and due timers, for each the delivery of a notification with
`channel_lend_pending`, for up to three runs of the handler in one interrupt, and
once more in `kernel_exit`. Part of it is over-approximation (512 steps for each
priority list, a full scan batch for each timer, the timer limit charged for each slot
visited). Confirming the values does not remove this; the charge for one tick must
get tighter first. A larger horizon does not help.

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
| console watcher, waits 50 ms or 10 ms | `servers/roottask/path/devtext.c:212-213`, `:231` |
| retry of a process exit | `servers/roottask/proc/exit.c:240` |
| stale mapped files | `servers/roottask/mem/vm-fd.c:1542` |

**4**, an assumption: no other thread is in a wait with a timeout. A blocked console
read would add one (`devtext.c:339`). The fixtures arm no timer in a measured run.
The kernel sets no limit.

## send_queue

- L2: **257**. The fixture queues 256 notifications with distinct values, so they
  are not merged (`chan-load.c:134-137`; the 256 is `--depth=256`,
  `scripts/milkv-duo/matrix.py:76`), and the measured one is added. One edge is
  outstanding at a time (`chan-load.c:28`).
- L0, L1: **1**, the measured notification. `ist` has no channel.

Assumption: nobody else sends to the channel of the fixture, and no longer queue of
another channel is walked on a measured path. Roottask's channel has no limit.

## robust_held

**2**, an assumption. The fixtures hold none. Roottask has two robust mutexes that
inherit priority, `text_mutex` and `text_out_mutex`
(`servers/roottask/path/devtext.c:805-806`). The kernel sets no limit.

## irq.timer

| Field | Value | Derivation |
| --- | --- | --- |
| `spacing` | 1000000 | `CONFIG_TIMER_HZ=1000`, 1 GHz (`docs/milkv-duo.md:4`) |
| `burst` | 5 | 1 + `timers_armed`, see below |
| `cost` | `@tick-vector+@tick-handler+@tick-exit` | the rows of path `tick` |
| `delays` | `trap,service,wake,rt` | every stage of M2 and M4 |

**The spacing alone is not a bound.** `arch_timer_program_next`
(`arch/riscv/cpu-misc.c:814-828`) arms the next interrupt earlier than one tick when
a timer is due earlier. Each early interrupt belongs to an armed timer, and a
periodic one is armed again at least 10 ms later. So in a window shorter than 10 ms
there are at most `timers_armed` early interrupts, and 1 more that was pending.

Assumptions: the window is shorter than 10 ms (not shown, see above);
the backlog interval of 100 us (`cpu-misc.c:783`, `:829`) is not used, which needs
more than 50 timers due at once; rounding of the deadline does not cause a second
early interrupt. The clock rate is from the document and was not measured.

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

## No defensible value

- **`exit_passes`** (needed by every `wake` bound and by `rt`): `kernel_exit` starts
  over at nine places (`arch/riscv/exit.c:218`, `243`, `274`, `294`, `332`, `342`,
  `362`, `375`, `379`) and has no counter. Each pass needs new work: a deferred
  settle, a timer, a pending preemption, a special return or an asynchronous flag.
  A limit needs an argument about how often an interrupt can raise one of these
  again, or a limit in the kernel. A count measured on the board would be an
  observation and not a bound.
- **`pa_blocks`** (only for lock class PA, not for M2 or M4): the number in the line
  `pa_init: %u sysram blocks` at boot (`kernel/ext/pa.c:313`). No boot log of the
  board is in the repository.

## As rows of params.tsv

After confirmation; `exit_passes` and `pa_blocks` are missing on purpose.

```tsv
load	name	value
L0	threads	86
L1	threads	86
L2	threads	84
*	thread_slots	93
*	timers_armed	4
L0	send_queue	1
L1	send_queue	1
L2	send_queue	257
*	robust_held	2
*	horizon	1000000000
*	irq.timer.burst	5
*	irq.timer.spacing	1000000
*	irq.timer.cost	@tick-vector+@tick-handler+@tick-exit
*	irq.timer.delays	trap,service,wake,rt
```
