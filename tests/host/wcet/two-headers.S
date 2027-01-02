/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* One walk of a list that the compiler gave two headers, as in sync_enqueue. */
    .globl start, outer, inner
start:
    li      a1, 0
outer:
    addi    a1, a1, 1
inner:
    mul     a2, a2, a2
    beqz    a0, out
    ld      a0, 0(a0)
    beq     a0, a3, outer
    j       inner
out:
    ret
