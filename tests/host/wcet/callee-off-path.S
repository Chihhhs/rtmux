/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* The way to out does not pass the call of again, which calls itself. */
    .globl start, out
start:
    beqz    a0, 1f
    jal     again
    ret
1:  addi    a1, a1, 1
out:
    ret
again:
    beqz    a0, 2f
    jal     again
2:  ret
