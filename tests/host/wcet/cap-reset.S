/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* The counter starts again for every queue. */
    .globl start, queue, slot, timer, call, cap
start:
    li      s1, 0
    li      s2, 50
queue:
    li      s1, 0
    li      a2, 5
slot:
    ld      a0, 0(a1)
timer:
    ld      a0, 0(a0)
    beqz    a0, next
call:
    jal     fire
    addiw   s1, s1, 1
cap:
    bltu    s2, s1, out
    j       timer
next:
    addi    a2, a2, -1
    bnez    a2, slot
    addi    a3, a3, -1
    bnez    a3, queue
out:
    ret
fire:
    mul     a5, a5, a5
    ret
