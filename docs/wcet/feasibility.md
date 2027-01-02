# Can the bounds become finite?

**Every cost on this page is made up.** The numbers say how the analysis behaves, not how the board
does. No hit is assumed here in any bound; the variants are estimates, and `ipath.py` has none of
them. They were made with a one-off script that is not in the repository, so of the tables below
only the rows that charge every data access can be had again with `ipath.py` and made-up costs.

A bound of M2 or M4 exists only while the clock tick, as analyzed, needs less than the whole
processor: 1 quiet tick a millisecond (10^6 cycles) and one in 3.33 ms that expires a timer. The
tables below give the largest cost of a miss, a walk and a write-back, all three alike, up to which
that holds. The 10^6 and the 3,333,333 cycles are those periods at 1 GHz. Every other instruction costs 1 cycle, and "fetch rules" means that all seven
properties of `cache-model.tsv` are known.

## The quiet tick

With the fetch rules and after the bound on copies below, one quiet tick has 50,656 instructions,
2,080 fetch misses and 15,199 data accesses, each charged as a miss. So 88 % of the misses are data:

| Base of the address | Accesses | Known from the code |
| --- | --- | --- |
| stack (`sp`) | 5,447 (36 %) | the place in the frame, not the address |
| a fixed kernel object | 911 (6 %) | the address |
| any other pointer | 8,841 (58 %) | only what else uses the same pointer |

`xfer_memcpy` had 68 % of all data accesses before, as each copy counted as 256 bytes. On the paths
quiet, tick, ist and chan every call has a constant length of at most 56 bytes, which the generator
now reads from the code (E-COPY). This halved the data accesses of the quiet tick and needs no
property of the hardware.

## How far rules for data would get

| Data accesses that are charged as a miss | Data misses | Limit L0 | Limit L2 | L0, walk costs three times as much | L0, no fetch rules |
| --- | --- | --- | --- | --- | --- |
| all (this is what `ipath.py` does) | 15,199 | 9.7 | 7.9 | 5.9 | 3.4 |
| the first of each line in a basic block, same base register | 11,990 | 11.7 | 9.0 | 7.0 | 3.6 |
| and one a line in the copy loops | 10,440 | 12.7 | 9.5 | 7.6 | 3.7 |
| and none on the stack | 7,571 | 15.5 | 11.0 | 9.2 | |
| and none to a fixed object | 6,660 | 16.5 | 11.7 | 10.0 | |
| none at all | 0 | 108 | 106 | 64 | 4.9 |

The two rows that leave out whole groups are ceilings, not rules: the first access of a line on the
stack can miss, too.

The share of the data accesses that may miss at most, so that the tick converges:

| Cost | 8 | 10 | 12 | 16 | 20 | 30 | 40 | 60 | 100 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| L0 | all | 98 % | 80 % | 58 % | 44 % | 25 % | 17 % | 8 % | none |
| L2 | 97 % | 77 % | 63 % | 44 % | 34 % | 20 % | 13 % | 5 % | none |

## What follows

- Without the fetch rules no analysis of data helps: even with no data miss at all the limit is 4.9.
  The properties of task B come first.
- A rule for reuse in a basic block would raise the limit by about a third at most. It would need
  evidence that a line stays between two accesses (ways and replacement of the data cache, what the
  page walker and a prefetch put there). It decides the outcome only if the measured costs lie
  between 10 and 13.
- Stack and fixed objects together cannot get beyond 17. Most accesses go through pointers.
- So no analyzer for the data cache was written. Measure `miss`, `wb` and `walk` first. If they
  are above 17, the work of the tick has to shrink in the analysis, for example by what one
  pass of `kernel_exit` can do at most, as the quiet tick is charged 12 full passes.

If the sum does not converge, the analysis has found no bound. That is no proof that the latency
of the board has none.

A limit that is met is necessary for a bound and not sufficient. M2 also needs every
interrupts-off window closed, the longest stretch of a kernel call without a preemption point, the
trap entry and measured costs (`calibration.md`).
