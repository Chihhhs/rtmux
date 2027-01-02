/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* The cycle of two-entries.S around a list walk, which needs a bound of its own. */
    .globl start, mid, low, turn
start:
    beqz    a0, low
mid:
    addi    a0, a0, -1
turn:
    ld      a1, 0(a1)
    bnez    a1, turn
low:
    addi    a0, a0, -2
    bnez    a0, mid
    ret
