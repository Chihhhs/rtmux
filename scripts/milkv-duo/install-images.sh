#!/bin/sh
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
#
# Copy the images of build.sh to the SD card, one directory per configuration,
# and write images.tsv there and beside the images, where run.sh reads it.
# The build column is what a ThreadX image prints at boot; run.sh compares the two.
# The record column is the hash of the build.txt that the images came with, so that
# run.sh takes nothing from a later build into the manifest.
# All of them must come from one compiler, or a comparison of two systems would also
# be one of two compilers.
# Every configuration is checked before the first is copied: a refusal leaves the card
# and both images.tsv as they were.
# mksd.sh must have prepared the card: fip.bin and uEnv.txt come from it.
set -eu

die() { echo "install-images: $*" >&2; exit 2; }
images= mount=
while [ $# -gt 0 ]; do
    case $1 in
    --images) [ $# -ge 2 ] || die "$1 needs a value"; images=$2; shift 2 ;;
    --mount) [ $# -ge 2 ] || die "$1 needs a value"; mount=$2; shift 2 ;;
    *) die "usage: $0 --images <dir> --mount <mounted FAT partition>" ;;
    esac
done
[ -d "$images" ] || die "no image directory '$images'"
[ -d "$mount" ] || die "'$mount' is not a mounted directory"
for f in fip.bin uEnv.txt; do
    [ -f "$mount/$f" ] || die "$mount/$f is missing; run mksd.sh on this card first"
done

tsv=$(mktemp)
trap 'rm -f "$tsv"' EXIT
record=-
row() # <config> <file> <load address> <path> [build]
{
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$(wc -c <"$4" | tr -d ' ')" \
        "$(sha256sum "$4" | cut -d' ' -f1)" "${5:--}" "$record" >>"$tsv"
}
build_of() # <config> <image>: from the line that board.c prints
{
    LC_ALL=C tr '\0' '\n' <"$2" | LC_ALL=C sed -n "s/^image: config=$1 build=\([!-~]*\)\$/\1/p"
}
printf 'config\tfile\tload\tsize\tsha256\tbuild\trecord\n' >"$tsv"
dirty= compiler=
row - fip.bin - "$mount/fip.bin"
n=0
for d in "$images"/*/; do
    d=${d%/}
    c=${d##*/}
    # The QEMU twins never go to the board.
    case $c in *-qemu | '*') continue ;; esac
    flags=$(sed -n 's/^flags_sha256=//p' "$d/build.txt" 2>/dev/null) || flags=
    [ -n "$flags" ] && [ "$(sha256sum "$d/flags.tsv" 2>/dev/null | cut -d' ' -f1)" = "$flags" ] ||
        die "$d lacks the flags.tsv that its build.txt names; build $c again"
    record=$(sha256sum "$d/build.txt" | cut -d' ' -f1)
    found=0
    with=$(sed -n 's/^compiler=//p' "$d/build.txt" 2>/dev/null) || with=
    [ -n "$with" ] || die "$d/build.txt names no compiler; build $c again"
    [ "$with" = "${compiler:=$with}" ] || die "$c was built with $with, others with $compiler"
    for f in "$d"/*.bin "$d"/initramfs.cpio; do
        [ -f "$f" ] || continue
        b=${f##*/}
        case $b in initramfs.cpio) load=0x88000000 ;; *) load=0x80200000 ;; esac
        id=
        case $c in
        TX*)
            id=$(build_of "$c" "$f")
            [ "$(printf '%s\n' "$id" | grep -c .)" = 1 ] || die "$f does not name one build of $c"
            case $id in *-dirty*) dirty="$dirty $c/$b" ;; esac ;;
        esac
        row "$c" "$c/$b" "$load" "$f" "$id"
        found=1
    done
    [ $found = 1 ] || die "$d holds no image"
    n=$((n + 1))
done
[ $n -gt 0 ] || die "$images holds no board configuration"
while IFS="$(printf '\t')" read -r c b _; do
    case $c in config | -) continue ;; esac
    mkdir -p "$mount/$c"
    cmp -s "$images/$b" "$mount/$b" || cp "$images/$b" "$mount/$b"
    cmp -s "$images/$b" "$mount/$b" || die "$mount/$b differs after the copy"
done <"$tsv"
cp "$tsv" "$images/images.tsv"
cp "$tsv" "$mount/images.tsv"
sync
# Two builds of different uncommitted sources have the same id.
[ -z "$dirty" ] || echo "install-images: warning: not from a clean commit, do not measure:$dirty" >&2
echo "install-images: $n configuration(s) on $mount"
