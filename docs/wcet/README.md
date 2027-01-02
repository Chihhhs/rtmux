# Conditional latency bounds (task M)

`scripts/wcet/gen-tables.py` writes the tables here, apart from `cache-model.tsv` and
the `.md` files other than `loops.md`. It reads the linked images and `scripts/wcet/paths.toml`.
Nothing in this directory is a cycle count, and no bound exists until task K has measured
`calib.tsv` on the board.

## From a calibration run to a verdict

```sh
scripts/wcet/calibrate.py --input <calibration run> --output calib.tsv

scripts/wcet/ipath.py --config R0+i \
    --paths docs/wcet/paths.tsv --loops docs/wcet/loops.tsv \
    --params docs/wcet/params.tsv --indirect docs/wcet/indirect.tsv \
    --excluded docs/wcet/excluded.tsv --sites docs/wcet/sites.tsv \
    --costs calib.tsv --interference interference.tsv --out bounds-R0.tsv

scripts/wcet/validate.py --matrix bounded.tsv --bounds 'bounds-*.tsv' --output validation.tsv
```

`irqoff.tsv` has to lie beside `bounded.tsv`. `--excluded` and `--sites` are options of
`ipath.py`, but the analysis needs both here: without the first, loops and calls that never run
on a measured path count, and without the second a PLIC access costs what a memory access does.
The tables name the ELF files by SHA-256, and another build is refused.

The cache model is pessimistic unless these are added:

```sh
    --cache-shape cache.txt --cache-model docs/wcet/cache-model.tsv --cache-system R0
```

`cache.txt` is the output of `cache-fit.py` (task B). In `cache-model.tsv` every property is
`unknown` now, so the options change nothing yet. [hw-properties.md](hw-properties.md) says how the
board is asked for them. For a short window the model can give a
little more than the pessimistic one, as it adds what an interruption evicts. Both are bounds.

## What a row of the output is

| Endpoint | Meaning | Use for task V |
| --- | --- | --- |
| `trap`, `service`, `wake`, `rt`, `irqoff` | a bound, under the assumptions that the row lists | compared |
| `<endpoint>-part` | the sum of what was analyzed; `reason` says what is open | no bound, `incomplete` |
| `<endpoint>-none` | no number; `reason` says which cost, parameter or loop is missing | no bound, `incomplete` |

A missing piece only takes the bounds that need it. `ipath.py` writes the others and exits with 1;
`validate.py` compares them and also exits with 1, as the validation is not complete.

`W_off` of the specification covers *every* window with interrupts off. So `trap` is a
part as long as one `irqoff` row is open, and `service` and `wake`, which contain it, are too. A
`W_off` for the windows of the measured programs only would be a smaller claim than the
specification asks for. The tables do not make it.

## Cost classes

Costs are in `calib.tsv`, one row a class. [calibration.md](calibration.md) lists the classes, what
a sample of each has to be, which of them the specification asks for and what none of them covers.
[feasibility.md](feasibility.md) says up to which costs the bounds exist at all.

## Files

| File | Content |
| --- | --- |
| `paths.tsv` | the stages of M2 and M4, the interference and every window with interrupts off. `lock_number` is the class as `irqoff.tsv` prints it |
| `loops.tsv`, `loops.md` | loop bounds, and the argument for each |
| `excluded.tsv`, `indirect.tsv` | branches not taken, targets of indirect jumps |
| `sites.tsv` | instructions that access a device |
| `params.tsv`, `params-proposed.md` | parameters, and where they come from |
| `cache-model.tsv` | what is known of instruction fetches |
