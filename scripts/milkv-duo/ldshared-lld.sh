#!/bin/sh
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
#
# LDSHARED for a cross gcc that ignores -fuse-ld=lld because its linker path was
# fixed at configure time, as Homebrew's riscv64-elf-gcc is. It turns the gcc
# driver options RTMux passes into ld.lld options.
#
#   make CROSS_COMPILE=riscv64-elf- LDSHARED="$PWD/scripts/milkv-duo/ldshared-lld.sh"
set -eu
n=$#
while [ "$n" -gt 0 ]; do
    a=$1
    shift
    n=$((n - 1))
    case $a in
    -Wl,*)
        old_ifs=$IFS
        IFS=,
        # Each comma-separated part is one linker argument.
        set -f
        for part in ${a#-Wl,}; do
            set -- "$@" "$part"
        done
        set +f
        IFS=$old_ifs
        ;;
    -march=* | -mabi=* | -mcmodel=* | -fuse-ld=* | -g | -O*) ;;
    *) set -- "$@" "$a" ;;
    esac
done
exec "${LLD:-ld.lld}" -melf64lriscv -shared "$@"
