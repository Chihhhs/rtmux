/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* A cycle that is entered at mid and at low. Seven arrivals at mid and an entry at
 * low give 7 * mid and 8 * (low, bnez), which is what has to be charged.
 */
    .globl start, mid, low
start:
    beqz    a0, low
mid:
    addi    a0, a0, -1
low:
    addi    a0, a0, -2
    bnez    a0, mid
    ret
