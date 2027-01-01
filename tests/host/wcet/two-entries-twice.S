/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* Without top, this cycle with two entries still holds one: left and right, which
 * fork enters at both. So a row for an address of that one is needed, too.
 */
    .globl start, top, fork, left, right, low
start:
    beqz    a0, low
top:
    addi    a1, a1, -1
fork:
    beqz    a2, right
left:
    ld      a3, 0(a4)
    beqz    a3, low
right:
    addi    a3, a3, 1
    bnez    a3, left
    ret
low:
    bnez    a1, top
    ret
