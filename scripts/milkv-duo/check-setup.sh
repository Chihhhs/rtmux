#!/bin/sh
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
#
# Check the host before task D: tools, the three repositories, the serial port
# and the hub port. Writes $EVIDENCE/setup.txt. Exit 0 all present, 2 not.
set -eu
cd "$(dirname "$0")/../.."
EVIDENCE=${EVIDENCE:-$PWD/docs/evidence/milkv-duo}
SERIAL=${SERIAL:-/dev/ttyUSB0}
UHUBCTL=${UHUBCTL:-uhubctl}
cross=${CROSS_COMPILE:-riscv-none-elf-}
mkdir -p "$EVIDENCE"
out=$EVIDENCE/setup.txt
bad=0
: >"$out"
say() { echo "$*" | tee -a "$out"; }
miss() { say "MISSING $*"; bad=1; }

for t in "${cross}gcc" qemu-system-riscv64 clang ld.lld dtc llvm-objdump \
    llvm-readelf llvm-nm cbmc frama-c mcopy python3 gh stty sigrok-cli \
    "${UHUBCTL%% *}"; do
    if p=$(command -v "$t"); then
        say "ok $t $p: $("$t" --version 2>&1 | head -n 1)"
    else
        miss "$t"
    fi
done

repo() # <dir> <pinned commit>
{
    if ! head=$(git -C "$1" rev-parse HEAD 2>/dev/null); then
        miss "repository $1"
    elif git -C "$1" merge-base --is-ancestor "$2" HEAD 2>/dev/null; then
        say "ok $1 $head (contains $2)"
    else
        miss "$1 is at $head, which does not contain $2"
    fi
}
repo . a158754cbb5338de272174f3813fbd557e603cd1
repo "${THREADX_ROOT:-../threadx}" 'v6.5.2.202603b_rel^{commit}'
repo "${TM_ROOT:-../thread-metric-benchmark}" f61cbf5503d9851bed4780f593e1e1c4a805abe7

if [ -r "$SERIAL" ] && [ -w "$SERIAL" ]; then
    say "ok serial $SERIAL"
else
    miss "read and write access to the serial port $SERIAL"
fi
if [ -z "${HUB:-}" ]; then
    miss "HUB (uhubctl location and port of the board)"
elif hub=$($UHUBCTL $HUB 2>&1) && echo "$hub" | grep -q 'Port [0-9]'; then
    # ppps is per-port switching; ganged cuts every port of the hub at once.
    say "ok hub $HUB: $(echo "$hub" | grep -m 1 'status for hub')"
else
    miss "a switchable hub port at $HUB: $(echo "$hub" | tail -n 1)"
fi
[ $bad = 0 ] || { say "check-setup: FAIL"; exit 2; }
say "check-setup: PASS"
