# What RTMux has to emit for the decomposition

For whoever writes `kernel/core/tm-trace.c` and `kernel/include/tm-trace.h`. The
format is in `trace-format.md`; `tm-trace.c` in the `milkv-duo256m` example of the
ThreadX tree is a working writer, about 410 lines with what only the modules need
(`TM_TRACE_MODULES`). Nothing of this exists in the kernel yet.

## Kernel stream

One buffer for the hart, under `CONFIG_INSTRUMENTATION`, of the 24-byte records.
Write a record when the gate is not 0; keep the open frames up to date always.
Interrupts are off from the stamp until the record is complete.

| Event | Where | Record |
|---|---|---|
| trap entry and return | `__strap_entry` and the way out, as near to the edges as possible. System calls, too: `detail` 8 | `ENTER`, `EXIT` class 1 |
| system call | around the dispatch, inside the trap frame | class 2, `detail` the call number |
| lock | where `pc_kspin_depth` becomes 1 and where it becomes 0 again | class 4, `detail` a lock class, or 0 |
| SBI call | around the `ecall` | class 3 |
| thread switch | once when the old thread is given up, once when the new one is chosen | `SWITCH_OUT`, `SWITCH_IN` |

Rules that `decompose.py` enforces:

- Frames close in the reverse order. A lock that is released after a frame opened
  inside it has closed is fine; one that outlives the frame it was taken in is not.
- The open frames go with the thread. A thread that waits in a system call leaves
  with trap and service open and has to come back with both. This needs one
  `uint64_t` in the thread. If the scheduler's lock is held across the switch and
  released by the other thread, close its frame before `SWITCH_OUT`; the switch
  then includes it.
- A switch to the same thread gets no record, or both.
- `thread` is any number that names a thread for the whole run. Idle is a thread
  like the others, if RTMux has one.
- Stamps never go back within the stream. `cpu_stamp()` is right when booted with
  `rtmux.cycles=1`. Without it that is `time`, which the format does not allow.
- Full means `dropped++`, never overwriting.

The preemptive test makes 32 records a round on `TX`. On RTMux every call adds a
trap frame and its locks, so 1 MiB may not hold 1,024 rounds; count one round first.

## User side

`tm-operation.c` of the Thread-Metric tree runs in the test process. It compiles
with the RTMux headers, which is all that has been checked. It needs:

- `-DTM_TRACE`, `-I$(TM_DIR)/ports/common/c906` and the file itself in the build of
  the tests, in a build of its own.
- `rtmux.cycles=1`, or `rdcycle` traps in U-mode.
- `tm_exit()` in `ports/rtmux/main.c` to call `tm_operation_finish()` when the code
  is 0, and to fail if that returns 1. See `exit()` in `ports/threadx/c906/tm_c906.c`.
- The five functions of `tm-operation.h`, over a request such as the one of
  `cost-calib`:

| Function | Kernel part |
|---|---|
| `tm_trace_start(gate)` | empty the buffer and keep the gate. It is an address in the test process and the kernel reads it in every context, so translate it once and use the kernel's own mapping. The page must stay in place until the stop |
| `tm_trace_stop(info)` | forget the gate; return records, capacity, dropped, unbalanced |
| `tm_trace_read(first, to, n)` | copy n records, up to 170 |
| `tm_trace_describe()` | none: print `TRACE run system=RTMUX board=virt\|c906 clock=cycle mode=tm-<test>` and a `TRACE name` line for each call, lock and SBI number |
| `tm_trace_option(name, fallback)` | none: take `--sample-every=` and `--trace-ops=` from `argv`. `main()` refuses arguments it does not know |

The table takes the configuration from the `image: config=...` line of the log, and
`RTMUX` if there is none.

The marks in the tests work as they are. The interrupt handler is a thread on
RTMux, so its context (8) is found in a thread and not in a trap, and that thread
counts as part of the round.

## How to tell that it works

```sh
scripts/wcet/decompose.py --input <dir with the logs> --output /tmp/d.tsv
```

It has to exit with 0 for all eight tests in QEMU. An unbalanced stack names the id
and what the target had open, in the packed form in hexadecimal: `201` is a service
(2) with a trap (1) inside it.
