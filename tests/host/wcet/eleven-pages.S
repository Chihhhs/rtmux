/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* Three rounds over eleven pages, one more than the data micro-TLB holds, so a
 * walk a page is not enough.
 */
    .globl start, turn
start:
    lui     a0, 0x20
    li      a2, 33
    lui     a3, 0x1
turn:
    ld      a1, 0(a0)
    add     a0, a0, a3
    addi    a2, a2, -1
    bnez    a2, turn
    ret
