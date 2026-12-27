/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* Eight passes, so the back edge is taken seven times. */
    .globl start, turn
start:
    li      a0, 8
turn:
    addi    a1, a1, 1
    addi    a0, a0, -1
    bnez    a0, turn
    ret
