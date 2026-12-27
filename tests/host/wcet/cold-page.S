/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* One load from a page that nothing touched before. */
    .globl start
start:
    lui     a0, 0x20
    ld      a1, 0(a0)
    addi    a1, a1, 1
    ret
