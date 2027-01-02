#!/bin/sh
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
#
# Build one configuration of the latency project and save its images.
set -eu

usage()
{
    cat <<EOF
usage: $0 --config <name> [--jobs <n>] [--print-config]

  R0 R0x R1..R6 RA    RTMux board builds; append +i for CONFIG_INSTRUMENTATION
  R0-qemu R1-qemu R2-qemu R3-qemu R5-qemu R6-qemu
                      their QEMU twins
  TX TX100 TXnc TXM   ThreadX, through build.sh of the ThreadX tree; needs the
                      pins of task C in $EVIDENCE/wiring.tsv
  TX+t TXM+t          the same two with the trace points of task L
  --print-config      write the effective .config to stdout and stop

RTMux images hold the Thread-Metric tests when TM_ROOT has them.
  THREADX_ROOT (../threadx)  TM_ROOT (../thread-metric-benchmark)
  EVIDENCE (docs/evidence/milkv-duo)
  CROSS_COMPILE (riscv-none-elf-)  one compiler for RTMux, ThreadX and the tests

Images go to build/milkv-duo/images/<name>/. Your .config is put back at the end.
flags.tsv beside them holds the flags of every compilation and link (build-flags.py);
for that, each build starts from empty object directories.
Exit status: 0 built, 2 unknown configuration, missing option or compiler, or
failed build.
EOF
}

die() { echo "build: $*" >&2; exit 2; }

name= jobs=4 print=0
while [ $# -gt 0 ]; do
    case $1 in
    --config) [ $# -ge 2 ] || die "--config needs a name"; name=$2; shift 2 ;;
    --jobs) [ $# -ge 2 ] || die "--jobs needs a number"; jobs=$2; shift 2 ;;
    --print-config) print=1; shift ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
    esac
done
[ -n "$name" ] || { usage >&2; exit 2; }
cd "$(dirname "$0")/../.."

base=$name instr=0 qemu=0
case $base in *+i) instr=1; base=${base%+i} ;; esac
case $base in *-qemu) qemu=1; base=${base%-qemu} ;; esac
all="UP_LOCKS SEM_FASTPATH TICKLESS_FULL THEAD_STIMER NOTIFY_INDEX"
case $base in
R0 | R0x) opts= ;;
R1) opts=UP_LOCKS ;;
R2) opts=SEM_FASTPATH ;;
R3) opts=TICKLESS_FULL ;;
R4) opts=THEAD_STIMER ;;
R5) opts=NOTIFY_INDEX ;;
R6) opts=SCHED_UP_FAST ;;
RA) opts=$all
    grep -qs '^config SCHED_UP_FAST$' Kconfig kernel/Kconfig arch/riscv/Kconfig &&
        opts="$opts SCHED_UP_FAST" ;;
TX | TX100 | TXnc | TXM | TX+t | TXM+t) opts= ;;
*) die "unknown configuration $name" ;;
esac
tm=$(cd "${TM_ROOT:-../thread-metric-benchmark}" 2>/dev/null && pwd) || tm=
threadx=$(cd "${THREADX_ROOT:-../threadx}" 2>/dev/null && pwd) || threadx=
rev() { git -C "$1" describe --always --dirty --abbrev=40 --exclude='*' 2>/dev/null || echo none; }
info() # <build>
{
    echo "config=$name"
    echo "build=$1"
    echo "rtmux=$(rev .)"
    echo "threadx=$(rev "$threadx")"
    echo "thread-metric=$(rev "$tm")"
    echo "compiler=$compiler"
    echo "config_sha256=$(sha256sum "$img/config" | cut -d' ' -f1)"
    echo "flags_sha256=$(sha256sum "$img/flags.tsv" | cut -d' ' -f1)"
}
# From here on every part is built with a toolchain that notes each command it runs.
record_flags()
{
    wrapped=$(python3 scripts/milkv-duo/build-flags.py wrap --cross "$CROSS_COMPILE" \
        --dir "$tmp/tools" --log "$tmp/notes") || die "$name: cannot record the flags"
    CROSS_COMPILE=$wrapped
}
write_flags() # [--path <NAME>=<dir>]...
{
    python3 scripts/milkv-duo/build-flags.py collect --log "$tmp/notes" --out "$img/flags.tsv" \
        --path "TOOLCHAIN=$toolchain" --path "TOOLCHAIN=$tmp/tools" --path "RTMUX=$PWD" \
        ${threadx:+--path "THREADX=$threadx"} ${tm:+--path "TM=$tm"} "$@" ||
        die "$name: no record of the flags"
}
# The ThreadX makefiles have other defaults, and Thread-Metric's takes CC and AR from
# the environment: what is recorded here has to be what they use.
CROSS_COMPILE=${CROSS_COMPILE:-riscv-none-elf-}
export CROSS_COMPILE
unset CC AR
compiler=$("${CROSS_COMPILE}gcc" --version 2>/dev/null | head -n 1)
[ -n "$compiler" ] || [ $print = 1 ] || die "no compiler ${CROSS_COMPILE}gcc; set CROSS_COMPILE"
img=build/milkv-duo/images/$name
toolchain=$(dirname "$(dirname "$(command -v "${CROSS_COMPILE}gcc" 2>/dev/null || echo /none/bin/gcc)")")
tmp=
trap '[ -z "$tmp" ] || rm -rf "$tmp"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
case $name in
TX | TX100 | TXnc | TXM | TX+t | TXM+t)
    [ $print = 0 ] || die "$name has no RTMux .config"
    [ -n "$tm" ] && [ -n "$threadx" ] || die "$name needs THREADX_ROOT and TM_ROOT"
    wiring=${EVIDENCE:-docs/evidence/milkv-duo}/wiring.tsv
    [ -f "$wiring" ] || die "$name needs $wiring (task C)"
    trace=
    case $name in *+t) trace=--trace ;; esac
    mkdir -p "$img"
    tmp=$(mktemp -d)
    record_flags
    # What make finds built already, it does not build, and so leaves no note of.
    rm -rf "$tm/build/c906/$name"
    # A build that fails from here on must not leave new images beside an old record.
    rm -f "$img/build.txt"
    TM_ROOT=$tm "$threadx/ports/risc-v64/gnu/example_build/milkv-duo256m/build.sh" \
        --config "${name%+t}" $trace --wiring "$wiring" --out "$img" --jobs "$jobs" >&2 ||
        die "$name: the ThreadX build failed"
    write_flags --path "OUT=$img"
    sum=$(cat "$img"/*.bin | sha256sum | cut -c1-12)
    info "$sum" >"$img/build.txt"
    echo "build: $img ($sum)"
    exit 0 ;;
TX*) die "$name: ThreadX has no such build" ;;
esac
if [ $qemu = 1 ]; then
    case $base in R0 | R1 | R2 | R3 | R5 | R6) ;; *) die "$base has no QEMU twin" ;; esac
    [ $instr = 0 ] || die "$name: a QEMU twin has no +i build"
    defconfig=configs/qemu-latency-r0.config
else
    defconfig=configs/milkv-duo-latency.config
fi
for o in $opts; do
    grep -qs "^config $o\$" Kconfig kernel/Kconfig arch/riscv/Kconfig ||
        die "$name needs CONFIG_$o, which is not in Kconfig yet"
done

tmp=$(mktemp -d)
saved=$tmp/saved
mkdir "$saved"
[ ! -f .config ] || cp -p .config "$saved/config"
restore()
{
    if [ -f "$saved/config" ]; then cp -p "$saved/config" .config; else rm -f .config; fi
    rm -rf "$tmp"
}
trap restore EXIT

set --
for o in $opts; do set -- "$@" "$o=y"; done
[ $instr = 0 ] || set -- "$@" INSTRUMENTATION=y
[ "$base" != R0x ] || set -- "$@" PROCESSORS_MAX=8
{
    make DEFCONFIG="$defconfig" defconfig
    [ $# = 0 ] || python3 tools/kconfig/setconfig.py --kconfig Kconfig "$@"
} >"$saved/log" 2>&1 || { cat "$saved/log" >&2; die "$name: configuration failed"; }
for a; do
    grep -qx "CONFIG_$a" .config || die "$name: Kconfig did not accept $a"
done
[ $print = 0 ] || { cat .config; exit 0; }

out=$PWD/build/milkv-duo/obj/$name
rm -rf "$out" # as above: a partial build notes only part of the flags
record_flags
# An image without the tests is still good for every other mode.
if [ -f "$tm/ports/rtmux/Makefile.inc" ]; then
    export TM_ROOT="$tm"
else
    unset TM_ROOT
    echo "build: no RTMux port in TM_ROOT, so the image lacks the tm-* modes" >&2
fi
mkdir -p "$out" "$img"
make -j"$jobs" OUT="$out" startup >&2 || die "$name: kernel build failed"
kernel=$out/arch/riscv/rtmux-kernel.bin
[ -f "$kernel" ] || die "$name: no $kernel"
sum=$(sha256sum "$kernel" | cut -c1-12)
# init prints this line, so a log names the image that made it.
make -j"$jobs" OUT="$out" IMAGE_ID="config=$name build=$sum" initramfs >&2 ||
    die "$name: initramfs build failed"
[ "$(sha256sum "$kernel" | cut -c1-12)" = "$sum" ] ||
    die "$name: the kernel changed while the initramfs was built"

rm -f "$img/build.txt" # as above
cp "$kernel" "$img/kernel.bin"
cp "$out/arch/riscv/rtmux-kernel" "$img/kernel.elf"
cp "$out/initramfs.cpio" "$img/initramfs.cpio"
cp .config "$img/config"
"${CROSS_COMPILE}nm" -n "$img/kernel.elf" >"$img/kernel.map"
write_flags --path "OUT=$out"
info "$sum" >"$img/build.txt"
echo "build: $img (kernel $sum)"
