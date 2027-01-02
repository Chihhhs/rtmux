# GPIO loopback wiring: sources and assumptions

Chosen 2027-01-02: output GP16 (header pin 21), input GP17 (pin 22), ground pin 23.
**Nothing here has been checked on a board.**

## Status

| Level | State |
| --- | --- |
| Documentary | Pin, pad, bit and register values agree with the sources below |
| Offline | `check-wiring.py --no-readback` finds no disagreement with the DTB. It exits 2, as the mux readbacks are missing |
| Board | **Pending.** No mux readback, measurement or connection |

## DTB

The checks use `vendor.dts`, which is **not in this repository**: it is decompiled from vendor
firmware, and no licence was found for the DTS sources in milk-v `duo-buildroot-sdk-v2` at
v2.0.1 (no licence file on their path or at the root, no notice in the board file or the
included files that were read). To make it again:

1. Take `milkv-duo256m-musl-riscv64-sd_v2.0.1.img.zip` from release v2.0.1 of
   `milkv-duo/duo-buildroot-sdk-v2`, SHA-256
   `8feddefb8f588f390ff8a2a3039b2e3444666e78b105d6845c16f2963eff590c`. The release publishes
   no checksum; this one was computed from the download used here.
2. Copy `fip.bin` from the FAT partition of the image, which starts at sector 1. SHA-256
   `f306b6c1af1874e96d522f5969ac1dd47b4f3429f9f828066853c526aabe25c6`.
3. The DTB that OpenSBI carries starts at offset `0x2f800` of `fip.bin`; its length is in its
   header. SHA-256 `3adb7d4da617df33aa332d7cca53be6d9c77fb3c85b5d2048cde40dd8bb87dfd`.
4. `dtc -I dtb -O dts` (1.8.1 here) gives `vendor.dts`, SHA-256
   `b6c84663c573ed7a6b92cea0ce07eb2ab959208043036387303ae35265f27259`.

## Sources

| Source | Gives |
| --- | --- |
| `duo-256m-v1.01-schematic.pdf`, PDF page 5 | J3 pin 21 = net GPIO16 = `EMMC_CMD` = XGPIOA[23]; pin 22 = GPIO17 = `EMMC_DAT1` = XGPIOA[24]; pin 23 ground; supply `VDDIO_SD0_EMMC` = 3V3; the two nets go only to J3 and the SoC |
| `04_SG2002_PINOUT.xlsx`, sophgo-hardware `d20275b` (SHA-256 `a20e1d2f...c148`) | function select `0x0300105C`, `0x03001060`; 3 = XGPIOA; reset function 1 (SPI NOR); reset states |
| `cv181x_reg_fmux_gpio.h`, SDK v2.0.1 | offsets `0x5c`, `0x60`; field mask `0x7` |
| `cvi_board_init.c` of the board, SDK v2.0.1, and U-Boot in the v2.0.1 `fip.bin` | both pads set to function 3 at boot |
| SG2002 TRM v1.02 (SHA-256 `26ed9508...da00`) | GPIO0 at `0x03020000`, interrupt 60 on the C906 at 1 GHz (Table 3.2); boot straps are `EMMC_DAT3` and `EMMC_DAT0` (chapter 4) |
| milkv.io Duo256M page | the same pin numbers; 3.3 V logic |

## Assumptions and open points

- The board is revision 1.01 as drawn, with no eMMC, SPI NOR or SPI NAND part on these nets.
- Out of reset, `EMMC_DAT1` drives **high** (`SPINOR_CS_X`), and `EMMC_CMD` is an input with a
  pull-up. The loopback therefore connects a driven pad to an input until U-Boot sets the mux.
- What the boot ROM and early firmware do with these pads is not documented, so contention
  during boot or reset is unresolved. **A direct wire between pins 21 and 22 is not approved.**
- A 470 ohm series resistor is a candidate to be validated, not the approved configuration.
  3.3 V / 470 ohm = 7.0 mA is calculated from the resistor alone with a nominal supply; no
  current limit of the pads has been established, and neither current nor edge timing has
  been measured.
- The conditions for connecting the pins are in `CHECKLIST.md` ("Power and sanity boot",
  steps 6 and 7) of the operator's local firmware directory, which is not in this repository.
  The method actually used is to be recorded in `connection.txt` beside this file and named
  with the results of each formal experiment.
- After the mux is set and before the fixture drives the output, both pads are inputs, CMD pulled
  up and DAT1 pulled down (about 60 kohm each), so the line sits near half the supply.
- Analyzer: D0 on pin 21, D1 on pin 22, ground on pin 23, inputs only.
