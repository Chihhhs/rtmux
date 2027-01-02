# The hardware properties behind the bounds (task B)

`scripts/wcet/fetch.py` uses seven properties of the instruction side, and the other bounds rest
on four more facts about the board. This page says what each one means, how it is tested, and
when it may be used. **Nothing here has run on the board.** Every property in
[cache-model.tsv](cache-model.tsv) stays `unknown` until the evidence below exists.

| Part | What it does |
| --- | --- |
| `tests/userland/rt-latency/fetch-probe.c`, `fetch-probe-code.S` | the experiments, in U-mode; prints rows and judges nothing |
| `scripts/milkv-duo/fetch-report.py` | judges the rows of several boots |
| `scripts/milkv-duo/fetch-report-test.py` | tests the report on logs of made-up processors |
| `counter-calib`, `cache-probe`, `cost-calib` | used as they are: clock and counters, cache shape, costs |

## Experiment and verdict

An experiment of finite length can show that a property is false. It cannot show that something
never happens, or that the largest value seen is the largest possible. So the report keeps two
columns apart.

| Word | Experiment | Verdict |
| --- | --- | --- |
| `consistent` | the controls worked and no sample speaks against it | never a verdict |
| `confirmed` | - | consistent, and a document shown to hold for the SG2002 claims the same (`--basis`, see below). Only the clock ratio and `pa_blocks` need no basis: they are numbers that were measured or read |
| `contradicted` | over 1 % of the samples, or a single one where the claim allows none (SC, machine mode) | the same; also if a basis for this chip claims something else |
| `inconclusive` | a control failed, too few samples or boots, exceptions of up to 1 %, or several explanations | the same; also `consistent` without a basis for this chip |
| `unsupported` | an event does not count, a mode does not count, or the kernel lacks something | the same |

The 1 % line only separates a property that is false from a rare disturbance that has to be
explained. Rare exceptions are never rounded down to `consistent`.

The RTL of openC906 (commit b0c06eb1) and the C906 user manual are reasons to expect something and to
choose a test. Neither is shown to describe the C906B of the SG2002, so neither confirms anything.

## How the tests work

- **Residency.** Evict a line, do something, wait, jump to the line, and see whether event 0x02
  (instruction cache miss) advanced. By the RTL the event counts a request, not a fill by a
  prefetch. The tests therefore look at the later probe, not at the count during the action.
- **Eviction.** 12 jumps to other lines of the set. They agree with the victim in the virtual and
  in the physical index, because the manual (7.1) gives a virtually indexed, physically tagged
  cache. 12 is enough for FIFO of up to 6 ways. For another policy the `cold` control fails.
- **No large page.** One page in each 2 MiB has other rights, so the pool is mapped in 4 KiB pages.
- **Disturbance.** A sample counts only if `instret` grew as in an undisturbed one. An interrupt or
  a trap adds instructions and rejects the sample.
- **Code.** Uncompressed, not relaxed, each shape on its own page. The places are drawn at random
  from a fixed seed.

Controls that each log has to pass, or all six cache properties are `unsupported`:

| Control | Shows |
| --- | --- |
| `cold` misses and `warm` hits in 99 % of the samples, by event and by time | the event counts, eviction works, a hit is a hit |
| `sxstatus` without PMDU, PMDS and PMDM | the counters run in every mode |
| `c906: ... events=2,d,24` | the firmware programmed the events that the fixture reads |
| `mhint` without IPLD and DPLD | the prefetchers are off |
| number and CRC-32 of the rows | the serial line lost nothing |

## What may serve as a basis

`--basis` takes a table like `cache-model.tsv` with a fifth column, `applies`.

| `applies` | For | Effect |
| --- | --- | --- |
| `SG2002` | a document that is shown to describe the C906B of this chip, or the source of the firmware that was booted | can confirm a consistent result, and contradicts one that differs |
| `general`, or no such column | the C906 user manual and the public openC906 RTL. Neither says how the C906B of the SG2002 was configured | is named in the line; the verdict stays `inconclusive`, also if every test passed |

The report refuses an openC906 or RTL source with `SG2002`. Whoever writes `SG2002` has to say in
`source` why the document applies. No such document is known today for any row but `A-MTRAP`,
where the source of the booted OpenSBI with the patch of task A says what machine mode does. For
`time_untrapped` the same source covers one half only, see there.

The specification lets a bound be conditional, as on the costs and on `Asserted` loop rows whose
assumption id every dependent bound carries. For the caches it asks that a hit be *shown*, and it has
no such status for a property of the processor. So the report has no verdict "assumed". If a bound
is ever given under one of these properties without confirmation, it has to name the property as an
assumption, and the row in `cache-model.tsv` stays `unknown`.

## Line size and fetches from elsewhere

Two facts stand under the seven and have no row in `cache-model.tsv`.

**`line_bytes`.** `fetch.py` takes 64 from `cache.txt`, where `cache-fit.py` writes it as a constant.
Until the board has run `half_even` and `half_odd`, it is an unverified parameter. They jump into the
second half of a line: with 64 bytes the first half is there and the next line is not, for even and
for odd lines. A shorter or a longer line makes all cache properties `inconclusive`, as every test
counts in lines.

**`fetch_local`.** A wrong fetch goes only where the code at hand can go. By the RTL the branch target
buffer compares 16 bits of the address and no ASID. After a branch 64 KiB away, code without any
branch can be predicted to jump. The wrong line is then no static successor, and no value of
`fetch_ahead_lines` covers it. `fetch.py` does not model this. `alias_*`: straight code runs where a
branch ran before, 4 KiB to 1 MiB away.

- An `alias` test that finds the target contradicts `fetch_local` and `fetch_ahead_lines`. Then the
  rules `lines`, `resident` and `pages` may not be used before the model is changed.
- If none does, the case stays open: a finite number of places was tried, in one address space, and
  nothing shows that the buffer held the branch. `fetch_ahead_lines` is not confirmed before
  `fetch_local` is.

## The seven properties

### icache_isolated

*Means:* only instruction fetches fill the instruction cache. No load, store, walk or prefetch does.

*Tests:* `half_even` and `half_odd` jump into the second half of a line and then probe that line
and the next one. `data_line` loads from a line of code. `load_sweep` and `store_sweep` make 2048
accesses, most of which miss the data cache and the TLBs, while four lines of code stay resident.

*Consistent:* the same line is there, the next is not, the loaded line is not, and no sweep evicted
a line. In a boot **with** the prefetcher at least half of the next lines are there. Without that
boot, a test that sees no prefetch proves nothing.

*Limits:* holds only for boots with `rtmux.noprefetch=1`. The measured programs have to run like
that, too. Walks are covered only as far as the sweeps cause them. The sets and ways of `cache.txt`
are not checked by this.

### icache_replacement

*Means:* each set replaces in the order of the fills (`fifo`), or the least recently used line.

*Tests:* `trace`: 12 other lines set the state of a set, then 64 random jumps to 2 to 6 lines of it.
The report replays each jump in a model and compares hit and miss one by one.

*Consistent:* of FIFO and LRU with 1, 2, 4 and 8 ways, exactly one explains every jump of every trace.
*Inconclusive:* a second one differs in no more than 1 % of the traces, so they can not be told apart,
or `cache.txt` has another number of ways. *Contradicted:* none explains 99 % of the traces, as with
random replacement.

*Support:* the manual (7.1) says FIFO with two ways, for the C906 in general. *Limits:* traces test the
sets where the pool lies, not every set, and only orders in the list are ruled out.

*Set construction:* a trace uses lines that agree in the virtual and in the physical page number modulo
`colours` (16 or 4 pages), so they share a set under either index, if a way is no larger. Without the
physical address, or without enough such pages, the fixture ends with `UNSUPPORTED`.

### fetch_ahead_lines

*Means:* `n`: after a wrong prediction of a conditional branch or direct jump, the wrong fetches lie
in the line of the other static successor and the `n` lines after it.

*Tests:* `taken_*`: a branch is taken six times and then not; its old target is a run of eight
lines. `behind_*`: what follows a taken branch, a `jal` and a `jr` is the run. `_60` puts the target
at the end of a line, and `_late` lets the condition wait for 12 divisions.

*Consistent:* a wrong fill was provoked in at least half of the samples of one `taken` test, the last
of the eight lines never was there, no line was there without the one in front of it, and no `alias`
test found a line of another branch's target (`fetch_local`, above). The value is the farthest line
seen. **It can refute a smaller `n` and cannot establish one.** A bound needs the
number of requests that the fetch unit can have under way, from documentation of the vendor.

### fetch_stray_lines

*Means:* `n`: a return or an indirect jump may fill up to `n` lines from anywhere.

*Tests:* `behind_jr*`: a `jr` goes six times to one place and then to another; the old place is
probed. `return_60*`: a function returns to another address than its call pushed; the lines behind
the call are probed. The report adds the line of the call, which is resident anyway.

*Consistent* and *limits:* as for `fetch_ahead_lines`. A stale target in an unrelated place is not
probed.

### itlb_keeps_page

*Means:* a fetch from the page of the fetch before it needs no walk, also after loads and after one
wrong path in between.

*Tests:* a jump within a page after 0, 1, 16 and 2048 loads from other pages (`itlb_*`), and after a
wrong path to another page (`itlb_wrong_*`). `itlb_other` jumps to another page after 2048 loads and
has to show a walk. A sample counts only if the code was in the cache.

*Consistent:* no jump had a data cache miss of a walk, or took more than 2 cycles longer than the
slowest jump without loads. *Contradicted:* more than 1 % did.

*Limits:* a refill from the large TLB takes 3 cycles or more by the manual and shows only in the time.
Events 3 and 5 would count it, but the firmware programs others.

### icache_blocking

*Means:* no fetch is served before the fill of every earlier one, also of a wrong one, has ended.

*Tests:* in `taken_0` and `taken_60` the right way is resident and the wrong one is not; in `_hot`
both are. `y` is the time from the branch to the end of the right way.

*Consistent:* wherever the wrong line was filled, the right way took at least half of a fill longer
than in `_hot`. *Contradicted:* in more than 1 % of the samples the difference is below a quarter of a
fill. *Limits:* shows that the right way waits for this fill, not that no other case exists.

### time_untrapped

*Means:* reading the CSR `time` does not trap to machine mode.

*Tests:* 20000 reads between two reads of `instret`, in batches of 100. A trap handler retires
instructions. An interrupt spoils one read, so the reads of a batch that are not exact, less the timer
interrupts that the kernel counted over it, are `alone`.

*Consistent* needs all of these:

- no read `alone`, for `time` and for `cycle` as the control. There is no share of bad reads that is
  accepted
- machine mode counts: `mxstatus` and `sxstatus` stop no mode, `mcountinhibit` does not stop `instret`,
  and `cycle` gained 39.6 to 40.4 for each tick of `time` over all batches. Time spent in a mode that
  does not count would be missing there
- the firmware read back `mcounteren` with TM (bit 1) set

*Contradicted:* every read retired more. *Inconclusive:* anything between.

*Basis:* finite reads do not show that no read ever traps. That follows only from a document: TM is set
and never cleared (the OpenSBI patch), and this core has the CSR `time` in hardware. For the second
there is only the RTL today.

*Limits:* this firmware only. The test runs in U-mode. A trap depends on `mcounteren.TM` for S-mode
and on both registers for U-mode, so a read that does not trap in U-mode does not trap in S-mode.

## The other four

| Item | Test | Confirmed | Limits |
| --- | --- | --- | --- |
| `A-LRSC` | the LR/SC loops of `cost-calib`, line hot and cold, 4 and 8 bytes. An SC in a run without an interrupt may not fail | `consistent`: no failed SC. The manual (7.2.3) clears the monitor only by SC, for the C906 in general, so it supports and does not confirm | interrupts are on here. **The same loop in the kernel with interrupts off is still needed** |
| `A-MTRAP` | 10000 windows of 50000 turns of a loop. More instructions than the loop has need a timer interrupt that the kernel counted | `alone=0`, some windows with a timer interrupt, and a basis: OpenSBI v1.9 as built with the patch | about 10⁹ cycles of watching. A rarer source is not seen. "Once per call" rests on the source of OpenSBI alone |
| clock | `counter-calib`: cycles per tick of the 25 MHz `time` over 10 s | 39.6 to 40.4 in all boots | a ratio. The bounds need no more, as periods are given in `time`. Cycles per second need an outside clock |
| `pa_blocks` | `pa_init: <n> sysram blocks` of a boot with `-v` | the same in all logs | this image and memory size |

## What could mislead

- `cache-probe` builds its conflict sets from physical addresses only. The instruction cache has a
  virtual index, so `icache_ways` and `icache_sets` hold only if both addresses agree in the index
  bits. The line `pages va= pa=` of `fetch-probe` shows how its own pool lies, not that of
  `cache-probe`. With `--cache` the report says so and takes the ways only as one more candidate. If the
  fit gives `unknown` or disagrees with the traces, suspect this first. A run where they agree does not
  establish `icache_sets`.
- On QEMU there is no cache. `fetch-report.py` exits with 2 on logs made with `--no-hpm`.
- `--only=` is for looking at one test. The report refuses such a log.

## On the board, in this order

Each step decides if the next one means anything. `RAW=$EVIDENCE/raw`; `SERIAL` and `HUB` are set as
in `docs/milkv-duo.md`. The image is R0+i: the kernel has to give physical addresses.

```sh
run="scripts/milkv-duo/run.sh --config R0+i"

# 1. Clock, counters, prefetch bits (task A)
$run --mode counter-calib --boots 3 --out $RAW/A/default
$run --mode counter-calib --boots 3 --bootarg rtmux.noprefetch=1 --out $RAW/A/noprefetch
$run --mode counter-calib --boots 3 --bootarg rtmux.noclintee=1 --out $RAW/A/noclintee
scripts/milkv-duo/counters-report.py --input $RAW/A --output $EVIDENCE

# 2. pa_blocks
$run --mode counter-calib --bootarg -v --out $RAW/hw/verbose

# 3. Cache shape (task B)
$run --mode cache-probe --boots 3 --bootarg rtmux.noprefetch=1 --out $RAW/B/R0
scripts/milkv-duo/cache-fit.py --input $RAW/B --output $EVIDENCE/cache.txt

# 4. The properties, and the control with the prefetcher on
$run --mode fetch-probe --boots 3 --bootarg rtmux.noprefetch=1 --out $RAW/hw/noprefetch
$run --mode fetch-probe --out $RAW/hw/prefetch
scripts/milkv-duo/fetch-report.py --cache $EVIDENCE/cache.txt \
    --prefetch $RAW/hw/prefetch/boot-*.log \
    --other $RAW/A/default/boot-*.log $RAW/hw/verbose/boot-*.log \
    -- $RAW/hw/noprefetch/boot-*.log | tee $EVIDENCE/hw-properties.txt

# 5. Only now the calibration matrix, see cost-calib.md
```

Step 1 fails: stop, as no counter can be trusted. Step 4 `unsupported`: fix what the line names
before step 5. A log of `fetch-probe` has about 560 KB on QEMU, which is some 50 s at 115200 baud.
No run on the board has been timed.

`cache-fit.py` takes the name of the system from the directory, and `fetch-report.py` looks for
`R0` (`--system`).

## What the results decide for task K

| Result | Consequence for `cost-calib` |
| --- | --- |
| step 1: a mode does not count, or the ratio is off | do not start the matrix |
| `cold` or `warm` fails | `miss` and `alu` of code have no meaning, as event 0x02 is their check |
| `icache_isolated` contradicted with the prefetchers off | samples of a code miss may hold other fills; find the cause first |
| `icache_replacement` not `fifo` with two ways | the 1984 jumps between two uses of a line may not evict it. `miscounted` of the class `miss` shows if so |
| `itlb_keeps_page` contradicted | short classes can hold a refill of the TLB; their maximum stays safe, their median is not that of the bare instruction |
| `icache_blocking` contradicted | `branch` can omit a part of a wrong fill; `fetch.py` then charges late fills |
| `time_untrapped` contradicted | `csr:time` is the cost of a trap, and each read of `time` is a cut |
| `A-LRSC` contradicted | `atomic` may not be used as the cost of one try; the retry loops need a bound |
| `A-MTRAP` contradicted | every sample and every bound can hold a machine mode trap that nobody counted |

`walk` of `cost-calib` keeps its own check (`cached_walk_all_missed`). No test here replaces it.

## What others have to provide

| From | What | For |
| --- | --- | --- |
| kernel | LR/SC pairs with interrupts off, pairs and failures printed | `A-LRSC` |
| kernel | the count of machine timer interrupts next to that of `sbi_set_timer` | "once per call" of `A-MTRAP` |
| firmware | a second event setup with 3, 5 and 6 (I-uTLB, large TLB, wrong prediction) | `itlb_keeps_page` by count instead of time |
| T-Head or Sophgo | fetch requests under way after a wrong prediction; the configuration of the C906B, or a statement that the C906 manual describes it | the two line counts, which no test can confirm; every row whose support is `general` today |

## Status

The branch starts at `b110a88`, the calibration fixture of task K, because `fetch-probe` links its
timed CSR reads and LR/SC loops. Neither that fixture nor the analyzer is changed.
