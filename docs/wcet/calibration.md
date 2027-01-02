# What task M needs from a calibration run

For task K (`cost-calib`) and the GPIO polling fixture (`gpio-loopback --poll`). Nothing here has
been measured yet, so there is no `calib.tsv` and no bound has a number. Costs alone will not
give M2: interrupts-off windows are still open (`loops.md`), the longest stretch of a kernel call
without a preemption point is not analyzed, and the trap entry below has no term.
`calibrate.py` turns the logs into `calib.tsv`; `ipath.py` uses the maximum of
each class and refuses a bound that needs a class without a row.

## Requirements for every class

- Unit: cycles of `rdcycle` on the C906B at the clock of the measured runs, loads L0 to L2.
- At least 100,000 valid samples per class and load. A sample that an interrupt hit is not valid.
- The log has one header line a class, then its records (metric `CALIB`, variant the class), and
  `RTMux cost-calib: PASS`:

  ```
  CALIB class=<c> kind=<total|increment> includes=<a,b|-> base=<class|-> sample=<single|block> per=<n>
  ```

  `d1` is the empty bracket and `d3` the whole one. Cost = (largest `d3` − smallest `d1`) / `per`.
- `total` is the whole cost, `increment` is what is added to `base`.
- Use `sample=single` wherever the cost can vary. A `block` gives the worst *average* of `per`
  instructions, which is no upper limit for one of them.
- `ipath.py` adds the classes of an instruction up and does not read `includes`. A class must
  therefore not contain the cost of another one, apart from what this page says.

## Classes

"Spec" says whether the specification of task K asks for the class. The others are proposed
additions: without them the bound in the last column has no number.

| Class | Spec | One sample is | Used for |
| --- | --- | --- | --- |
| `alu load store mul div amo lrsc` | yes | one instruction, all caches hit | every instruction |
| `branch` | yes | one mispredicted branch, call or return | every branch, `jal`, `jalr` |
| `fence:fence fence:sfence.vma` | yes | one fence, with a full store buffer | locks; address space switch |
| `csr:cycle csr:fcsr csr:satp csr:scause csr:sepc csr:sie csr:sscratch csr:sstatus csr:time` | yes, as `csr` | one access | trap entry and exit, time stamps |
| `miss` | yes | what a miss adds to a hit, without a dirty victim | every fetch and data access that is not known to hit |
| `wb` | yes | what a dirty victim adds to a miss | every data miss |
| `walk` | yes | what a TLB miss adds, with the loads of the walk missing, too | as `miss` |
| `sbi` | yes | an SBI timer call and back; firmware code and data not cached; no timer interrupt inside | `sbi_set_timer` in every stage that sets the timer |
| `mmio:plic-claim mmio:plic-complete` | yes | one access to the register | `service` and `wake` of M2 |
| `mmio:plic-enable mmio:plic-priority mmio:plic-threshold` | **no** | one access to the register | mask and unmask, also in `W_off` |
| `mmio:gpio` | **no** | one *write* to the GPIO block, as `irq_source_clear` does it | the handler of M2 |
| `mtrap` | **no** | one machine-mode timer interrupt, seen from S-mode as a gap in a tight loop; firmware not cached | every bound |
| `ecall` | **no** | `ecall` of a program to the first instruction of the vector | `wake` of M2, M4 |
| `sret` | **no** | `sret` to the next instruction, to user and to supervisor mode | trap exit |
| `C_hw` | **no** | store to the pin until the PLIC shows the source pending | `trap` of M2, once |

`fence`, `csr` and `mmio` stand in for a `fence:<x>`, `csr:<x>` or `mmio:<x>` without a row.

## GPIO polling fixture

`_COST_CALIB_PENDING` already takes the span that `C_hw` needs. `gpio-loopback --poll` prints only
its minimum, mean and maximum. For `calibrate.py` it would have to write one record a span, after

```
CALIB class=C_hw kind=total includes=- base=- sample=single per=1
```

The span contains the last turn of the polling loop, so it is a little too long, which is safe.
Until then its `max=` can be entered by hand as a row of `calib.tsv`; say so in the report.

## What contains what

| Pair | Overlap |
| --- | --- |
| `C_hw` and trap entry | None, and there is a **gap**: `C_hw` ends at the pending bit, and the analysis begins at the first instruction of `__strap_entry`. Nothing covers the time between, in which the core takes the interrupt. |
| `C_hw` and `W_off` | None. `W_off` is the wait with interrupts off after the source is pending. |
| `sbi` and `mtrap` | None, if no sample of `sbi` contains a timer interrupt. `sbi` is the call that sets the timer, `mtrap` the later interrupt of that timer. A bound has one `mtrap` for each call and one for a timer that was set before. |
| `ecall` and `sbi` | None. `ecall` is a trap of a program to the kernel, `sbi` one of the kernel to the firmware. |
| `walk` and `miss` | `walk` has its own misses inside. The access that needed the walk is charged a `miss` in addition. |
| `mmio:<x>` and `miss`, `wb` | None. Device memory is not cached. A `walk` is added. |
| `mmio:plic-claim` and `C_hw` | None. The fixture claims after its span has ended. |

The gap needs one more class, proposed as `trap_entry`: a pending and enabled interrupt to the
first instruction of the vector. It would be added once to `trap` of M2 and once to each tick.
`ipath.py` has no such term yet, so **a number for M2 is not complete without it**.

## Other values that only the board can give

| Value | From | Without it |
| --- | --- | --- |
| `cache.txt`: `line_bytes`, `R0.icache_size`, `R0.icache_ways`, `R0.icache_sets` | task B | every fetch misses |
| the seven properties in `cache-model.tsv`, each with its evidence | task B, [hw-properties.md](hw-properties.md); `csr:time` against `csr:cycle` is a cross-check of `time_untrapped` | the fetch rule that needs the property is off |
| `pa_blocks`, from `pa_init: <n> sysram blocks` of a boot with `-v` | any boot log | windows of the page allocator have no bound |
| the core clock in the measured runs | the `cycles_per_sec` of the board, with its log | the tick periods of `params.tsv` are cycles at 1 GHz (`docs/milkv-duo.md:4`); at a lower clock a period has fewer cycles |
| that on the C906B an `sc` after its `lr` succeeds with interrupts off (`A-LRSC`) | T-Head documentation or a test on the board | every bound and covered window that lists `A-LRSC` rests on an unconfirmed property |
| that machine mode interrupts only for the timer of `sbi_set_timer` (`A-MTRAP`) | read from OpenSBI v1.9; not tested on the board | the count of `mtrap` in every bound is unconfirmed |
