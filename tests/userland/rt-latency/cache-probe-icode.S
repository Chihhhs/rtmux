/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* Code for the instruction chase of cache-probe.c. */

    .option norvc
    .option norelax
    .text

/* void cache_chase_i(const uintptr_t *targets)
 *
 * Jumps through the array; its last entry is cache_chase_ret. The next target
 * comes from data, so the order is free, and only D-cache traffic is added,
 * which the I-cache miss event does not count.
 */
    .globl cache_chase_i
    .type cache_chase_i, @function
cache_chase_i:
    ld      t0, 0(a0)
    addi    a0, a0, 8
    jr      t0
    .size cache_chase_i, . - cache_chase_i

    .globl cache_chase_ret
    .type cache_chase_ret, @function
cache_chase_ret:
    ret
    .size cache_chase_ret, . - cache_chase_ret

/* One jump per 64-byte line. The probe copies it to every line of its pool. */
    .balign 64
    .globl cache_chase_slot
cache_chase_slot:
    ld      t0, 0(a0)
    addi    a0, a0, 8
    jr      t0
    .balign 64

    .section .note.GNU-stack, "", @progbits
