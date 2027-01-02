#!/bin/sh
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
#
# Boot the Milk-V Duo 256M unattended and capture one measurement mode (task D).
# This script checks its input, sets the line and records the run; the serial
# dialogue with U-Boot is board-session.py.
set -eu

usage()
{
    cat <<EOF
usage: $0 --mode <mode> --out <dir> [--config <name>] [--boots <n>] [--seed <n>]
          [--timeout <s>] [--bootarg <token>]... [--fixture-arg <arg>]... [--dry-run]

defaults: --config R0 --boots 1 --seed 20261217 --timeout 7200 (per boot)
--mode tm-all runs the eight Thread-Metric tests, <n> boots each, shuffled.
STATUS lines of a boot (tm-port-test, tm-capacity) also go to <dir>/status.tsv.

environment:
  SERIAL      serial port of the board console        (/dev/ttyUSB0)
  HUB         uhubctl location and port of the board  (e.g. "-l 1-1 -p 2")
  UHUBCTL     uhubctl command                         (uhubctl)
  IMAGES_TSV  written by install-images.sh  (build/milkv-duo/images/images.tsv)
  EVIDENCE    evidence directory            (docs/evidence/milkv-duo)

exit status: 0 every boot passed; 1 every boot finished, at least one printed
FAIL; 2 missing input, or a boot that did not finish. Logs are always kept.
EOF
}

die() { echo "run: $*" >&2; exit 2; }
num() { case $2 in '' | *[!0-9]*) die "$1 needs a number, not '$2'" ;; esac; }

config=R0 mode= boots=1 seed=20261217 timeout=7200 out= dry=0
nl='
'
bootargs= fixture=
while [ $# -gt 0 ]; do
    case $1 in
    --dry-run) dry=1; shift; continue ;;
    -h | --help) usage; exit 0 ;;
    --config | --mode | --boots | --seed | --timeout | --out | --bootarg | --fixture-arg)
        [ $# -ge 2 ] || die "$1 needs a value" ;;
    *) usage >&2; exit 2 ;;
    esac
    case $1 in
    --config) config=$2 ;;
    --mode) mode=$2 ;;
    --boots) num "$1" "$2"; boots=$2 ;;
    --seed) num "$1" "$2"; seed=$2 ;;
    --timeout) num "$1" "$2"; timeout=$2 ;;
    --out) out=$2 ;;
    --bootarg) bootargs="$bootargs$2$nl" ;;
    --fixture-arg) fixture="$fixture$2$nl" ;;
    esac
    shift 2
done
[ -n "$mode" ] || die "--mode is required"
[ -n "$out" ] || die "--out is required"
[ "$boots" -gt 0 ] && [ "$timeout" -gt 0 ] || die "--boots and --timeout must be positive"

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
SERIAL=${SERIAL:-/dev/ttyUSB0}
UHUBCTL=${UHUBCTL:-uhubctl}
IMAGES_TSV=${IMAGES_TSV:-$root/build/milkv-duo/images/images.tsv}
EVIDENCE=${EVIDENCE:-$root/docs/evidence/milkv-duo}
[ -f "$IMAGES_TSV" ] || die "no $IMAGES_TSV; run install-images.sh first"
awk -F '\t' -v c="$config" '$1 == c { f = 1 } END { exit !f }' "$IMAGES_TSV" ||
    die "$config is not on the card according to $IMAGES_TSV"
# An unknown mode would boot to a login prompt and burn the whole timeout.
case $config:$mode in
TX* | *:tm-*) ;;
*) grep -Eq "^$mode( |\$)" "$root/scripts/qemu-modes.txt" ||
    die "$mode is not a mode of userland/init (scripts/qemu-modes.txt)" ;;
esac
# The pins of task C: run in U-Boot (pin mux) and by the fixture.
wiring=
case $mode in
gpio-loopback | rt-board | chan-load | m2-gpio | m6-pmu | tm-interrupt-preemption | tm-all)
    wiring=$EVIDENCE/wiring.tsv
    [ -f "$wiring" ] || die "$mode needs $wiring (task C)" ;;
esac
if [ $dry = 0 ]; then
    [ -n "${HUB:-}" ] || die "HUB is not set, so the board cannot be power-cycled"
    [ -e "$SERIAL" ] || die "no serial port $SERIAL"
    command -v "${UHUBCTL%% *}" >/dev/null || die "$UHUBCTL not found"
    # The manifest takes the build from copies made now, since a build or an install
    # may replace the files during a run. It must be the build that was installed.
    snap=$(mktemp -d)
    trap 'rm -rf "$snap"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    built=${IMAGES_TSV%/*}/$config
    cp "$IMAGES_TSV" "$snap/images.tsv"
    cp "$built/build.txt" "$snap/build.txt" 2>/dev/null &&
        cp "$built/flags.tsv" "$snap/flags.tsv" 2>/dev/null &&
        flags=$(sed -n 's/^flags_sha256=//p' "$snap/build.txt") &&
        [ -n "$flags" ] && [ "$(sha256sum "$snap/flags.tsv" | cut -d' ' -f1)" = "$flags" ] ||
        die "$built lacks the flags.tsv that its build.txt names; build and install $config again"
    record=$(awk -F '\t' -v c="$config" '
        NR == 1 { for (i = 1; i <= NF; i++) if ($i == "record") k = i; next }
        k && $1 == c { print $k }' "$snap/images.tsv" | sort -u)
    [ "$(sha256sum "$snap/build.txt" | cut -d' ' -f1)" = "$record" ] ||
        die "$built/build.txt is not the record of the installed images in $IMAGES_TSV; run install-images.sh again"
    IMAGES_TSV=$snap/images.tsv
    info=$snap/build.txt
    # Raw data is never overwritten: a rerun takes a new directory.
    for f in "$out"/boot-*.log; do
        [ ! -e "$f" ] || die "$out already holds boot logs; give a new --out"
    done
    mkdir -p "$out"
    # GNU stty takes -F, BSD stty -f. board-session.py repeats this whenever
    # the port comes back after a power cycle.
    stty -F "$SERIAL" 115200 raw -echo 2>/dev/null ||
        stty -f "$SERIAL" 115200 raw -echo || die "stty failed on $SERIAL"
fi

. "$root/scripts/crash-signatures.sh"
export SERIAL UHUBCTL HUB RTMUX_BAD_RE
status=0
BOOTARGS=$bootargs FIXTURE_ARGS=$fixture python3 "$here/board-session.py" \
    --config "$config" --mode "$mode" --boots "$boots" --seed "$seed" \
    --timeout "$timeout" --out "$out" --images "$IMAGES_TSV" \
    ${wiring:+--wiring "$wiring"} \
    $([ $dry = 0 ] || echo --dry-run) || status=$?
[ $dry = 0 ] || exit $status
# Refused before the first boot: there is no run to record.
[ -f "$out/boots.tsv" ] || exit $status

# One manifest row per run, failed ones included.
val() { sed -n "s/^$1=//p" "$info" 2>/dev/null | head -n 1; }
sum() { awk -F '\t' -v c="$1" -v f="$2" '$1 == c && $2 == f { print $5 }' "$IMAGES_TSV"; }
# ThreadX has an image per mode, except that TXM holds Thread-Metric in one.
case $config:$mode in
TX*:tm-all) payload= ;;
TX*:tm-*) payload=$(sum "$config" "$config/tm_${mode#tm-}.bin") ;;
TX*) payload=$(sum "$config" "$config/$mode.bin") ;;
*) payload= ;;
esac
[ -n "$payload" ] || payload=$(sum "$config" "$config/kernel.bin")
mkdir -p "$EVIDENCE/flags"
# The table of one build, under its own hash: a later build cannot change it.
[ -f "$EVIDENCE/flags/$flags.tsv" ] || cp "$snap/flags.tsv" "$EVIDENCE/flags/$flags.tsv"
manifest=$EVIDENCE/manifest.tsv
old=$(printf 'run\tconfig\tmode\tboots\tseed\tstatus\trtmux\tthreadx\tthread_metric\tcompiler\tfip_sha256\tpayload_sha256\tinitramfs_sha256\tconfig_sha256')
new=$(printf '%s\tflags_sha256' "$old")
[ -s "$manifest" ] || printf '%s\n' "$new" >"$manifest"
# A manifest from before the flags were recorded: its runs get NA, not a guess.
if [ "$(head -n 1 "$manifest")" = "$old" ]; then
    awk -F '\t' -v OFS='\t' '{ print $0, NR == 1 ? "flags_sha256" : "NA" }' "$manifest" >"$manifest.new"
    mv "$manifest.new" "$manifest"
fi
printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$out" "$config" "$mode" "$boots" "$seed" "$status" \
    "$(val rtmux)" "$(val threadx)" "$(val thread-metric)" "$(val compiler)" \
    "$(sum - fip.bin)" "${payload:-NA}" \
    "$(sum "$config" "$config/initramfs.cpio")" "$(val config_sha256)" "$flags" >>"$manifest"
exit $status
