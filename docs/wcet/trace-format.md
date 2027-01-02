# Trace format of the decomposition (task L)

One format for `TX`, `TXM` and RTMux. `scripts/wcet/decompose.py` reads it and
splits the cycles of an operation into parts. `TX` and `TXM` write it, for M1 and
for the fixtures of M2, M3, M4, M5 and M7. M6 is not traced. The sections up to
"The modules" describe M1 and what all metrics share; "The metric fixtures" has the
rest.

The record and its numbers are defined in
`ports/common/c906/tm-operation.h` of the Thread-Metric tree (`TM_ROOT`).

## Operations

A traced operation is one **round** of a test: from just before its first action
to the counter increment that ends it. `operations.tsv` has the begin, the end and
the contexts of each test, and `decompose.py --check-operations $TM_ROOT` compares
it with the marks in the sources, those of the fixtures in `--threadx` (default:
`$THREADX_ROOT`, or `../threadx`).

A round of the cooperative and the preemptive test holds five of the counts that
the test reports, one for each thread; a round of the others holds one. Taking
each count as an operation of its own would make five of them overlap. The tables
divide by the counts, so their "operation" is the one of M1. Each log proves the
factor: the rounds times the counts have to match the totals that the test printed,
give or take one round.

**How an id travels.** Ids are the numbers of the rounds, from 1. A context that
lets another one run puts the id into that context's mailbox just before the
test's own action (`TM_OPERATION_PASS`), and the other takes it out when it runs
(`TM_OPERATION_TAKE`), in a thread or in the interrupt handler. All contexts of a
test share one address space on all three systems. No system call, message or
kernel object is added. A lost handoff leaves a mailbox empty and a repeated one
fills it twice, so both show up in the ids.

**Sampling.** `--sample-every=N` (1 to 1,024, default 1) traces the rounds whose
id is a multiple of N, after 64 rounds of warm-up. `--trace-ops=M` (default 1,024)
ends the trace after M rounds. The trace is therefore a window of the run and not
all of it: at N = 1 the preemptive test makes about 770 bytes of kernel records a
round, 1,900 on `TXM`, and 30 s of that do not fit into the board. On ThreadX the
arguments go into `tx.run=`, as in `tx.run=tm-message,--sample-every=4`. The traced
image of `TXM` refuses `tm-all`: a log holds one trace.

Sampling N rounds apart makes the run as a whole faster. It does not make the
traced rounds cheaper, and the tracer keeps the open frames (below) at all times,
so a small cost stays in the other rounds as well.

## Records

24 bytes, little endian:

| Bytes | Field | Operation stream | Kernel stream |
|---|---|---|---|
| 0-7 | `stamp` | `cycle` | `cycle` |
| 8-15 | `value` | the id | the open frames before the event; for `SWITCH_IN` those of the thread that comes |
| 16-19 | `thread` | 0; for `RELEASE` the time ticks since the deadline | the running thread, 0 when there is none; for `SWITCH_IN` the one that comes |
| 20 | `type` | 1 `BEGIN`, 2 `JOIN`, 3 `END`, 4 `RELEASE` | 16 `ENTER`, 17 `EXIT`, 18 `SWITCH_OUT`, 19 `SWITCH_IN` |
| 21 | `class` | 0 | of the frame; 0 for a switch |
| 22-23 | `detail` | the context: a Thread-Metric thread id, or 8 for the handler | what the frame is |

| Class | Frame | `detail` |
|---|---|---|
| 1 | trap | the low 15 bits of `scause`, and bit 15 set for an interrupt |
| 2 | kernel service | a number that a `TRACE name` line explains |
| 3 | SBI call | the same |
| 4 | outermost kernel lock, from acquire to release | the same |
| 5 | argument checks of the module manager | the same |

**Open frames** are packed one class to a byte, the innermost in the lowest, so at
most eight may nest. This is the nesting stack of the hart. It belongs to the
running thread: a switch stores it with the thread that leaves and loads that of
the thread that comes. A service that waits is thus still open when its thread
runs again. Since every record carries the stack as the target saw it, the reader
follows along and notices a missing event at the next one.

**Two streams.** `tm-operation.c` writes the operation stream in the mode that the
test runs in, and the kernel writes its own. Both read `cycle` on one hart, so the
reader merges them by the stamp. A kernel event with the same stamp as an edge of a
round or as a join is refused, since its order is not known.

**The gate** is a 32-bit word in `tm-operation.c`, not 0 while a traced round is
open. The kernel makes a record only then. It opens before the stamp of `BEGIN` is
taken and closes after that of `END`, so nothing inside a round is missed; what
falls outside is ignored.

## Buffers

| Stream | Records | Size | Worst case at the default 1,024 rounds |
|---|---|---|---|
| operation | 12,288 | 288 KiB | 7,168, cooperative |
| kernel, `TX` | 43,690 | 1 MiB | about 32,800, preemptive |
| kernel, `TXM` | 131,072 | 3 MiB | about 82,200, preemptive |

A buffer does not wrap. An event that finds it full is counted in `dropped` and
lost, and the test runs on. The image then prints `CASE trace-dropped FAIL` and
ends with `FAIL`, and `decompose.py` exits with 1. A trace that is too long is
never cut to what fits: ask for fewer rounds, or build with larger buffers
(`TM_OPERATION_RECORDS`, `TM_TRACE_RECORDS`).

## Log

Printed after the last interval:

```
TRACE begin format=1 sample_every=1 warmup=64 operations=1024 sampled=1024 rounds=781510 cycles=... time_ticks=...
TRACE run system=TX board=virt clock=cycle mode=tm-preemptive
TRACE name class=2 detail=1 name=tx_thread_resume
TRACE thread id=2149641648 priority=10
TRACE stream name=operation hart=0 records=6144 capacity=12288 dropped=0 unbalanced=0
R <base64, up to 57 bytes>
C <block> <CRC-32 of the block, 8 digits>
TRACE stream-end name=operation blocks=37
TRACE stream name=kernel hart=0 ...
TRACE stream-end name=kernel blocks=193
TRACE end
```

- `operations` were asked for, `sampled` were traced, and `rounds` were run.
- A fixture adds ` metric=M3 load=L0` to the `TRACE run` line, and its `mode` has no
  `tm-`. Without them it is M1, whose load is the `--load` of `decompose.py`. A
  ` variant=` and a ` test=` are needed only if `operations.tsv` has several rows for
  one mode of one system.
- `TRACE rate cycles=... time_ticks=...` is there when the stream has a `RELEASE`.
  ` role=timer` at the end of a `TRACE thread` line names the thread that wakes those
  that sleep.
- `cycles` and `time_ticks` are the length of the run since the first round. Their
  ratio turns the intervals of an untraced run into cycles.
- `board` is `virt` or `c906`. `mode` is `tm-` and the test.
- A block holds whole records, at most 170 of them, 4,080 bytes.
- `unbalanced` counts the exits that did not match on the target and the frames
  that would have been the ninth.
- Lines that start with `TRACE` and another word are ignored, so a system may add
  some. A change to a record or to the meaning of a field needs a new `format`.

## Parts

Each cycle between `BEGIN` and `END` goes to exactly one part: that of the
innermost open frame of the running thread.

| Part | Cycles |
|---|---|
| `thread` | the test, the porting layer and the marks, in the threads of the round |
| `service:<name>`, `sbi:<name>`, `lock:<name>`, `check:<name>` | the frame, without the frames inside it |
| `trap:<cause>` | the same, from the first stamp of the vector until the registers are restored. An interrupt handler of the test that runs in the trap is in here |
| `switch` | from `SWITCH_OUT` to `SWITCH_IN`, both for threads of the round and for others |
| `other-threads` | all that runs while a thread is switched in that takes no part in the round, traps and services included |

The threads of a round are those in which its marks ran.

Where the stamps are on `TX`:

- The trap entry is stamped after two stores, the trap exit and the switch in
  before the integer registers are loaded.
- The switch out is stamped once the registers of the thread are saved, so that
  save is in the service that gave up the hart. After a preemption it is stamped
  together with the trap exit, and the rest of the save is in the switch.
- The services are the calls of the porting layer, error checks included. What
  ThreadX calls inside is not split further.
- The M-mode timer interrupt and its time in the firmware cannot be seen from
  S-mode. They are in whatever was interrupted.
- The cost of a record is in the parts around it.

## Checks

`decompose.py` exits with 1 when:

- a stream dropped a record
- the target counted an unbalanced frame, a record does not carry the stack that
  the reader has, an exit does not match, a thread comes back with other frames
  than it left with, or a round does not end in the thread it began in with
  nothing open
- an id begins, joins a context or ends twice, never begins or ends, does not pass
  through the contexts of `operations.tsv` in their order, or is missing from the
  sequence
- fewer rounds were traced than asked for, or the test counted something else
- the log holds a `FAIL`

It exits with 2 when a log is damaged or cut short, or a test is missing.
`scripts/wcet/decompose-test.py` breaks a hand-made log in each of these ways.

Two more are judged only for `board=c906`, and printed as `unverified` for `virt`:

- **The parts add up within 5 %.** The sum of the parts is compared with the window:
  from the first `BEGIN` to the last `END`, divided by all the counts in between.
  The sum always equals the length of the traced rounds, so what is tested is the
  time between rounds. With N above 1 the window also holds untraced rounds, which
  are faster, so this test then includes the cost of tracing.
- **The traced median is within 5 % of the untraced one.** The window per count,
  median over the boots, against time per count of the `--untraced` intervals.

## The modules (`TXM`)

The kernel stream comes from the resident, with the hooks of `TX`, and
`tm-operation.c` is linked into the module. What differs:

- **A module request is a trap frame** (`detail` 8). In it is the dispatcher, a
  service frame named `module_dispatch`, and in that are first the argument checks
  and then the service itself, under the name that it has on `TX`. So
  `service:tx_queue_send` is the same code in both systems, and a request costs
  `trap:ecall-u`, `service:module_dispatch` and `check:*` on top of it.
- **The checks** are two functions of the module manager, `check:object` (is it a
  live object of this type) and `check:buffer` (may the module use this memory). A
  comparison that a dispatcher makes in line, such as that of a thread's owner, is
  in the dispatcher.
- **Where the stamps are.** The entry is stamped after one store in the vector. The
  record of a request is made before interrupts are enabled again, or one of them
  would come first. Its exit is stamped with all but `sp` loaded. A change of the
  address space is in `switch`.
- **The handler** of the interrupt test is a thread of the module, which the
  resident's handler wakes with `tx_semaphore_put`. Whether a context is in a trap
  is taken from the trace, so this needs no rule of its own.
- **The gate** is in a user page of the module, whose address the module hands over
  at the start. An interrupt that comes in user mode has `SUM` clear and could not
  read it, so the tracer sets `SUM` for that one load. Both page tables map the
  page. The resident forgets the address before it unloads the module.
- **The functions `tm_trace_*`** of `tm-operation.h` are requests to the resident,
  which checks every address and length. A request that is refused ends the test
  with `CASE trace-request FAIL`.
- **`cycle`** can be read in U-mode in the traced image only
  (`TXM_USER_COUNTERS=3`). The trace also adds a word to `TX_THREAD`, so that
  modules and a resident of which only one is traced do not work together.

## The metric fixtures

A round is one sample of the fixture, and the marks are just outside the stamps that
the fixture takes of it. Its warm-up (1,000 rounds) is that of the trace too. M7 has
none, as it keeps every interrupt, so its first samples have no trace. L1 runs the
load thread of the fixture, which is `other-threads`, and L0 has none.

| Metric | `kind` | Begins | Ends | Contexts |
|---|---|---|---|---|
| M2 `t3` | `mail` | before t0, which the store into the GPIO register follows | after t3 in the thread that is woken | 0 stores; 8 is the ISR on `TX` and the handler thread of the module on `TXM`; 1 is woken |
| M3 `late` | `release` | at the deadline | after the first `time` of the thread | 0 sleeps; the timer thread of ThreadX |
| M4 `round-trip` | `message` | before t0 in the client | after t3 in the client | 0 the client, 1 the server |
| M5 `pair` | `mail` | before t0 | after t3 | 0 |
| M7 `cycles` | `trap` | at the entry stamp of the trap | after the last stamp of the fixture, in the trap | 8 |

The other spans of a fixture (t1, t2, t2b, `get`) lie inside of these and are not
operations of their own.

**M3 has no code at its begin.** The fixture knows the deadline in `time` only. After
the end it reads `cycle` and `time` together (the tightest of eight pairs) and files a
`RELEASE`: the cycle, the id, and in `thread` the time ticks from the deadline until
then. The reader goes back from there with the `TRACE rate`, which the image measures
at the end over 10 ms without sleeping, because `cycle` may stop in `wfi` and `TXM`
idles in one. The begin is therefore good to about one tick of `time` (40 cycles on
the C906 at 1 GHz), and it is wrong by as much as `cycle` stood still between the
deadline and the trap, if it did. Two parts are new:

| Part | Cycles |
|---|---|
| `release` | from the deadline to the entry of the timer interrupt |
| `timer-thread` | the timer thread's own code. What it calls has its usual part |

`release` holds the lateness of the timer interrupt itself, the M-mode trap and, in
the idle loop, the way out of it. The trap that comes is charged to the round also
when it interrupts the load.

**M4 carries the id in the message.** The sequence number of the fixture is in the
request already, so nothing is added to it. On `TXM` client and server are two modules
with address spaces of their own; the server posts its joins to a page that the
resident maps into both in the traced image only, and the client, which owns the
operation stream, files them after the end of the round.

**M7 is known to be a round only when it is there.** The fixture arms the gate for the
next interrupt, and files the `BEGIN` after the `END`, with the entry stamp that it
measures from. So `BEGIN` has the same stamp as the trap's `ENTER`, which is the one
case in which that is right. The round ends inside of the trap; the way out is not in
the metric.

Checks besides those of M1, exit 1:

- an M3 or an M7 round does not begin with the timer interrupt, or the begin of M7 is
  not its entry
- the timer thread did not run exactly once in an M3 round
- an M2 round ends in another thread than the others, or a round with a frame open
  that does not belong there
- a message joined that no round sent, one did not come, or came twice
- the rounds and the samples of the fixture do not match in number, or a traced round
  has no sample

and exit 2: no `TRACE rate`, no `role=timer`, no samples in the log, an `operations.tsv`
that does not have the mode once, or a directory of `matrix.py --trace` in which a boot
of its `plan.tsv` is missing or has another density.

The two comparisons of 5 % apply to the fixtures as follows, again judged only for
`board=c906`:

- **Parts.** There is no window without gaps, as rounds are spaced. The mean sum of the
  parts is compared with the mean of what the fixture measured in the same rounds with
  its own stamps, which the trace did not take.
- **Traced median.** The median of the samples of the traced rounds against the median
  of all samples of the plain run. With N above 1 the other rounds are faster, and a
  median over all of them would pass whatever the tracing costs. That one is in the
  column `all_samples_error` of the summary, for information.

## Running

```sh
scripts/milkv-duo/matrix.sh --configs TX,TXM --loads L0,L1 \
    --metrics M1,M2,M3,M4,M5,M7 --boots 3 --trace --sample-every 1 --out <traced>
scripts/wcet/decompose.py --input <traced> --untraced <plain> --output <table>
```

The images are `TX+t` and `TXM+t` of `build.sh`. A directory holds one density, which
is in its `plan.tsv` and in the name of each run, and never plain runs as well.
`summarize.py` refuses both the plan and the logs. A fixture takes 1,024 N samples. M7
takes the 60,000 interrupts of its 60 s, which is enough for N up to 57.

## Extensions

**RTMux.** See `trace-rtmux.md`.

`predict.py` takes the rows of its `--config` from the table. For RTMux those are
the rows of the `+i` twin, the only build that can be traced.

**More harts.** A stream names its hart, and there would be one kernel stream for
each. Merging them is not defined.
