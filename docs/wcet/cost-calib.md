# The cost calibration fixture (task K, user part)

`cost-calib` times single operations in U-mode on the C906B. `calibrate.py` turns its records
into `calib.tsv`, and `ipath.py` reads the maxima from there.

**Nothing here has been measured.** The fixture has run only on QEMU, for its control flow,
instruction counts and output. What this page says about the board is a plan, or an assumption
that is marked as one. "RTL" is the public openC906 source, commit b0c06eb1. The SG2002 can be
configured in another way, so it is a reason to expect something, and no evidence for the board.

Files: `tests/userland/rt-latency/cost-calib.{c,S,h}`, `scripts/wcet/calib-report.py`. The metric
is `CALIB` in `scripts/milkv-duo/metrics.tsv`.

## What a number is

| Term | Here |
| --- | --- |
| Measured latency | `d3` and `d1` of one record: cycles between two `rdcycle`, and the same bracket without the operation |
| Derived estimate | `(d3 - smallest d1) / per`, with the smallest `d1` of all variants of the class under a load. Another variant may have a longer empty bracket, and then its cost comes out too large, never too small. With `sample=block` it is an average over 1000 instructions, so no single one of them was timed |
| Conservative calibration value | the largest of these over all boots of a load, at least 100,000 samples: `max` in `calib.tsv` |
| Justified upper bound | **none comes from this fixture.** A maximum that was seen is no proof that nothing is slower |

So a bound of `ipath.py` is conditional on "no operation costs more than its calibration value".

## Mapping

Owner U is this fixture; K is the kernel (`kernel/core/cost-calib.c`) and has to be written. The
common conditions are below the table. "Empty" is the bracket `d1`.

| Requirement of task K | Class | Owner | One sample | Depends on | Disturbed by | Check |
| --- | --- | --- | --- | --- | --- | --- |
| ALU block | `alu` | U | 1000 of one opcode, each waiting for the one before; 30 opcodes | code in the I-cache | I-miss | disassembly; each variant > 0 |
| load block | `load` | U | `ld`: 1000, pointer chase. `lw` to `lbu`: 1000 pairs with an `add`, so too long by that. `fld`: 1000, without waiting for the result | line in the D-cache | D-miss | as above |
| store block | `store` | U | 1000 of one width, and 1000 `sd` to 8 lines in turn | lines in the D-cache | store buffer | as above |
| multiply block | `mul` | U | 1000 of one opcode; `mulh*` with an `or` each | operands stay wide or odd | early end of the multiplier | as above |
| divide block | `div` | U | 1000, two pairs of operands in turn, half of the samples with hard operands | time depends on the operands | that the worst operands are not known | as above |
| AMO block | `amo` | U | 1000 with `.aqrl`, 9 kinds, and 2 plain | line in the D-cache, one hart | the other core | as above |
| LR/SC block | `lrsc` | U | 500 pairs, per instruction | the SC succeeds | an interrupt: sample rejected | last SC; `lrsc` lines |
| fence block | `fence-block` | U | 1000 fences, nothing to wait for. Not read by `ipath.py` | | | lower than `fence:fence` |
| fence | `fence:fence` | U | one fence behind 16 stores to 16 lines | the store buffer holds no more than that | | 5 kinds |
| fence | `fence:sfence.vma` | **K** | one `sfence.vma` | S-mode | | |
| mispredicted branch | `branch` | U | one branch, jump, call or return with a random target | no predictor knows random bits | a lucky guess: shorter, so only the maximum is of use | 4 kinds |
| CSRs of the trap path | `csr:cycle`, `csr:time`, `csr:fcsr` | U | one access and the wait for its result | `scounteren` | a trap to M-mode: sample rejected | `instret` |
| CSRs of the trap path | `csr:satp scause sepc sie sscratch sstatus` | **K** | one access | S-mode | | |
| miss, clean victim | `miss`, +`load` | U | data: one load of a random chase through 2 MiB, all lines clean. Code: one jump to a line that was not used for 1984 jumps | `rtmux.noprefetch=1`; one large page | refresh, the other core | data: event 4 advanced by exactly 1; code: event 3 by at least 1 |
| dirty write-back | `wb`, +`miss` | U | the same chase with every line modified. Empty: the clean one | as above | as above; a victim that leaves through a buffer | event 4 by exactly 1 in both; `wb` > 0; `sustained` line |
| TLB walk | `walk`, +`miss` | U | one load in a page not used for 2047 pages, behind a sweep of 128 KiB. Empty: another line of the page. With clean and with modified lines all over the cache | the TLB holds fewer than 2048 pages; the sweep evicts the page table entries | as above | event 4 by 1 to 4, and by 1 in the empty one; the report wants 4 in all: `verdict` |
| PLIC claim, complete | `mmio:plic-claim`, `mmio:plic-complete` | **K** | one access, one source pending | S-mode, interrupts off | another source | |
| GPIO read | `mmio:gpio` | U | one read, or one write and `fence iorw,iorw` | uncached mapping | bus traffic | 4 registers |
| `sbi_set_timer` | `sbi` | **K** | one call, deadline restored | | a timer interrupt inside | |
| M-mode timer interrupt | `mtrap` | **K** | the gap in a tight S-mode loop | a count of firmware timer entries | another interrupt | |
| not in the specification | `mmio:plic-enable`, `-priority`, `-threshold`, `ecall`, `sret`, `trap_entry` | **K** | see [calibration.md](calibration.md) | | | |
| not in the specification | `C_hw` | `gpio-loopback --poll` | the kernel side exists (`_COST_CALIB_PENDING`); the fixture prints no records yet | | | |

### Conditions of every sample

- Setup and warm-up are outside: memory is mapped and written first, and the first 1000 good
  samples of a class are dropped. Each sample runs its code twice and keeps the second pass
  (the jumps to code run three times: primer, cold, warm).
- The timed code is assembly, uncompressed, unrelaxed and aligned to 64 bytes. The compiler does
  not see it.
- The C906 issues in order, which is assumed here and not tested. An `add` that needs the result
  of a load or a CSR access holds back the closing `rdcycle`.
- `instret` has to grow by exactly the written instructions, and the events by the right number.
  A sample that fails is taken again, and counted in `stat`. The next sections say what that shows.
- Nothing is assumed about the replacement policy, the TLB size or the predictor beyond what the
  column "Depends on" says.

### What the second pass finds

The first pass is there for the code, the stack and the translations. It must not serve the
operation itself:

| Class | State before the timed pass |
| --- | --- |
| blocks, `csr`, `mmio` | the same code and data again: everything hits, which is what is wanted |
| `fence:fence` | the 16 stores are part of each pass |
| `branch` | each pass takes new random bits; the first one only loads the targets |
| `miss`, data | the second pass is the next step of the chase, another line. All 24,576 lines come once a round. The 4096 untimed steps before each 64 timed ones put 21 clean lines into a set of a 64 KiB, 4-way cache, on average. The results go to cache sets that the chase does not use |
| `miss`, code | primer, slot, slot: only the second jump finds a cold line. The primer has loaded the translation |
| `wb` | as `miss`, and each step modifies its line after both timed loads, so the 4096 steps leave modified victims |
| `walk` | the first pass loads a line of the sweep and never touches the page. The whole sweep is inside the second pass, in front of the timed load, and nothing else is loaded between |

The sweep fills each set of a 64 KiB, 4-way cache 8 times. That evicts everything if the
replacement is FIFO (RTL: `aq_lsu_rdl.v`) or LRU. If it is random, about one line in ten stays, and
`verdict` becomes `mixed`.

### What an exact instret shows

It shows that no instruction but the written ones retired between its two reads, **in a mode that
counts**. So it excludes interrupts, traps and emulated CSR accesses only under these conditions:

- `PMDU`, `PMDS` and `PMDM` (bits 10, 11, 13 of `mxstatus`) are 0. In the RTL each of them stops
  `cycle`, `instret` and the events in one mode (`aq_hpcp_top.v:625`), so an interrupt would be
  missing in the time as well. The OpenSBI patch of task A clears them. The fixture checks that a
  kernel call shows in `instret`, and `calib-report.py` checks the three bits in the `sxstatus` line.
- `mcountinhibit` does not stop the counter. 200 samples at the start have to show that.

An M-mode timer interrupt is followed by one of S-mode, so either shows it. An access to `time` that
is emulated shows only if M-mode counts.

It does **not** show that nothing disturbed the sample. DRAM refresh, the other core, DMA, a
write-back that is still under way, a miss in the code or a predictor cost cycles and no
instruction. They stay in the sample. Each makes it longer, so the maximum has what was met of them,
and the worst of them may not have been met.

### What the events show

| Sample | Wanted | Why |
| --- | --- | --- |
| data of `miss`, both sides of `wb`, the empty one of `walk` | event 4 = 1 | one load is between the two reads. 2 would be a walk (so the pool is no large page) or a second miss |
| code of `miss` | event 3 >= 1 | the way back to the loop is between the reads, too, but behind the end stamp |
| `walk` | event 4 = 1 to 4 | the data and at most three levels. RTL: a load of the walker counts as a read miss (`aq_lsu_dc.v:2460`) |

The specification lets a row record that the walker bypasses the cache. But event 4 = 1 is also what
a TLB hit gives. The fixture then says `no_walk_miss_seen`, and the report fails: `walk` must not be
used before the comparison of the next table has shown that there was a walk.

Event 4 does not tell a clean victim from a modified one, and the RTL has one victim buffer
(`aq_lsu_vb.v`). The hart can go on while it empties, so a single sample may miss a part of the
write-back. The line `sustained` has the cycles of 4096 misses without a pause, clean and dirty. The
report wants their difference for one step to be at most `wb` + `store`, and a clean step to be at
most `load` + `miss` + 4 `alu`.

### Tests that only the board can do

| Claim | Passes when | Otherwise |
| --- | --- | --- |
| all modes count | report: `the counters run in every mode` | no sample counts; fix the firmware |
| interrupts are rejected | `trapped` > 0 in the long classes, and `interrupted_runs` > 0 | find out if the tick runs |
| one miss a sample | no `FAIL ... another number of cache misses`; `miscounted` below 1 % of the kept | look at the page size of the pool |
| the walks are walks | `verdict=cached_walk_all_missed` in all nine logs | `mixed`: a longer sweep. `no_walk_miss_seen`: a boot with event 5, or the kernel's walk |
| the victims are modified, and nothing of `wb` is hidden | report: `wb covers misses without a pause`, and `dirty` above `clean` in `sustained` | `wb` is not usable as an increment |
| `time` is not emulated | `csr:time` has samples, and its median is near that of `csr:cycle` | `time_untrapped` stays `unknown` |

### What stops a run

| Condition | Result |
| --- | --- |
| `cycle`, `instret` or the events cannot be read in U-mode | `UNSUPPORTED`, exit 3 |
| they can be read but do not count | `UNSUPPORTED`, exit 3 |
| kernel without `CONFIG_INSTRUMENTATION`; no aligned 2 MiB | `UNSUPPORTED`, exit 3 |
| a class needs more than 8 times its samples, or a variant gets less than half its share | `FAIL`, exit 1 |
| no pins given | `mmio:gpio` is listed as missing, the others run |
| `--no-hpm`, `--no-instret`, `--rtc` (QEMU) | `UNVERIFIED class=`, which `calibrate.py` refuses |

## On the board

```sh
scripts/milkv-duo/build.sh --config R0+i   # then install the image, docs/milkv-duo.md
scripts/milkv-duo/matrix.sh --configs R0+i --loads L0,L1,L2 --metrics CALIB --boots 3 \
    --seed 20261217 --profile bounded --out "$EVIDENCE/raw/K"
for load in L0 L1 L2; do
    scripts/wcet/calib-report.py "$EVIDENCE"/raw/K/R0+i/$load/cost-calib/b*/boot-1.log ||
        echo "$load: not usable"
done
scripts/wcet/calibrate.py --input "$EVIDENCE/raw/K" --output docs/wcet/calib.tsv
```

L2 is for path `chan`. The pins come from `wiring.tsv`, as for `chan-load`. One boot sends 17 sets
of 34,000 records, about 25 minutes at 115200 baud; nine boots are about four hours.
`calib-report.py` prints each variant and fails if the prefetchers were on, a mode does not count,
the clock is not that of task A, an SC failed without an interrupt, a walk did not miss three times,
misses without a pause cost more than the increments say, or a class is missing. `calibrate.py`
checks none of this, so **its table may be used only if all three reports exit 0**.

The disassembly that the specification wants to be saved has the labels only in the object file
(`calib_<variant>_top` and `_last`):

```sh
riscv-none-elf-objdump -dr --no-show-raw-insn \
    "$(find build/milkv-duo/obj/R0+i -name cost-calib-asm.o)" > "$EVIDENCE/raw/K/cost-calib.dis"
```

On QEMU only the control flow can be tested:

```
rtmux.run=cost-calib rtmux.cycles=1 rtmux.hpm=1 rtmux.fixture=--rtc rtmux.fixture=--no-instret
```

With `-icount shift=0` and `rtmux.icount=0`, `--no-instret` can go, and the instruction counts
of all sequences are checked, too.

## What U-mode cannot isolate

| Open | Why | Needed |
| --- | --- | --- |
| a TLB miss as such | U-mode has no `sfence.vma`. The RTL has events for it (3 and 4: the small TLBs, 5: the large one), but the firmware programs 0x02, 0x0d and 0x24 | K: the same walk behind `sfence.vma`, to compare the maxima. Or one more boot whose firmware puts event 5 in the place of 0x24 |
| a wrong prediction as such | the same: event 6 | only the maximum of `branch` is used, so a lucky guess does no harm to a bound |
| that the pool is one large page | U-mode sees only that virtual and physical address fit one | K: the level of the leaf entry for a given address |
| an instruction fetch that walks | only data walks are timed. `walk` is used for both | K, or the assumption that there is one walker |
| a store that misses | the store buffer hides it. `miss` of a load is used | a statement on write-allocate and the store buffer, or an experiment |
| SC after LR with interrupts off (`A-LRSC`) | interrupts are on here; runs without one are counted | K: the same loop with interrupts off |
| that the worst operands, victims or DRAM state were hit | not controllable | documentation of T-Head; otherwise it stays an assumption |

## What the kernel side has to deliver

For each class marked **K**: 100,000 valid samples a load, L0 to L2, in the format of
[calibration.md](calibration.md). The simplest way in is an operation of `RTMUX_TCTL_COST_CALIB`
that returns `d1` and `d3` of one sample, taken with interrupts off. `cost-calib` can then print
them as another class, and the class leaves its list `kernel_classes`. Also needed:

1. `trap_entry`: pending and enabled to the first instruction of the vector. No bound of M2 is
   complete without it, and `ipath.py` has no term for it yet.
2. `mtrap`: the count of firmware timer entries that each gap is matched to.
3. The boot log with `sxstatus=... mhint=...`, `pa_init` and the core clock of the measured runs.
4. Nothing for the counters: the boot log has `scounteren`, and the line `c906: mxstatus=...` of the
   firmware has `mcounteren`, `mcountinhibit` and the events. Keep it with the logs.
5. For its own samples: `instret` and the events as here. The events count in every mode, so what the
   stamps enclose has to be all that runs between the reads.

## Where the specification, calibration.md and ipath.py differ

1. **Increments are charged twice**, see the next section.
2. The specification wants blocks for the fence and the mispredicted branch, calibration.md
   single ones. The fence has both. A block cannot make sure that each branch in it is
   mispredicted, so there is only the single one.
3. The specification wants a GPIO read, `ipath.py` needs the write. `mmio:gpio` has both, and
   its maximum is the larger one.
4. `alu` to `lrsc` are blocks, as the specification says. A maximum of averages is no limit for a
   single instruction; `calib.tsv` says so in `sample`.
5. There is no class `fence`, `csr` or `mmio`: `ipath.py` would use it for the kernel's classes
   that were not measured, and the bound would look complete.

## Inclusive and incremental costs

`alu` to `mmio:gpio` are whole operations (`total`). `miss`, `wb` and `walk` are what is added to
another one (`increment`), and that is what the fixture and `calib.tsv` hold, as calibration.md asks:

| Class | Holds | Does not hold |
| --- | --- | --- |
| `miss` | a load that misses less one that hits; a jump to a cold line less one to a warm line | the load or the jump |
| `wb` | a miss with a modified victim less one with a clean victim | the miss, the load |
| `walk` | a load that misses the TLB and the cache less one that misses the cache. So the misses of the walker, and the write-backs that they and the data cause | the miss of the data, the load |

With L, M, W and K for the costs of `load`, `miss`, `wb` and `walk` in `calib.tsv`, a load with all
of them costs at most L + M + W + K. The consumers do this:

| Consumer | Takes | Result |
| --- | --- | --- |
| `Paths.weight()` and `events()` of `ipath.py` | `Costs.get()`, which adds the bases: L+M, L+M+W, L+M+K, and `load` itself | 4L + 3M + W + K: **too much by 3L + 2M** |
| `Paths.weight()`, fetch | `get("miss")`, `get("walk")` | an instruction fetched with both is charged 2L + M too much |
| `Paths.longest()` for resident lines, `get("miss")` a line | L + M | L too much a line |
| a segment `calib:<class>` | `get()` | right: the operation stands alone there |
| `predict.py`, `calib:<class>` | the median in the table, without its base | right only where the delta means the increment. The median is over all variants |

With made-up costs of L 4, M 40, W 16 and K 100 a load costs 160, and `ipath.py` charges 252.
The error can only make a bound larger, so the costs of the fixture can be used as they are, and
the bound is loose. Nothing in this fixture makes up for it, and the table must not be changed to
hide it. For task M: `weight()`, `events()` and the resident lines should add the increment alone,
`segment()` should go on using `get()`. This is right only as long as the base has its own charge,
as `load` has in `weight()`, and a fetch needs no `load`.
