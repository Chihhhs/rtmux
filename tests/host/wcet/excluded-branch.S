/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* Nothing bounds the walk at turn; a configuration may never go there. */
    .globl start, turn
start:
    addi    a1, a1, 1
fork:
    bnez    a0, turn
    ret
turn:
    ld      a0, 0(a0)
    bnez    a0, turn
    ret
