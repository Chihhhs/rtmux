/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* void counter_loop(uint64_t n, struct counter_raw *r): n (>= 1) turns of a
 * two-instruction loop between two reads of instret, cycle and time. The loop
 * retires exactly 2n instructions; everything else between the two instret
 * reads is the constant overhead b. Uncompressed and unrelaxed, so the count
 * and the layout are those written here.
 */
    .option norvc
    .option norelax
    .text
    .balign 64
    .globl counter_loop
    .type counter_loop, @function
counter_loop:
    rdtime a2
    rdcycle a3
    rdinstret a4
1:  addi a0, a0, -1
    bnez a0, 1b
    rdinstret a5
    rdcycle a6
    rdtime a7
    sub a4, a5, a4
    sub a3, a6, a3
    sub a2, a7, a2
    sd a4, 0(a1)
    sd a3, 8(a1)
    sd a2, 16(a1)
    ret
    .size counter_loop, . - counter_loop
