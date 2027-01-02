/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* panic returns when a0 is 0, whatever its name says, so the walk behind its call
 * counts, and nothing bounds that.
 */
    .globl start, turn
start:
    beqz    a1, 1f
    jal     panic
turn:
    ld      a0, 0(a0)
    bnez    a0, turn
1:  ret
panic:
    beqz    a0, 2f
3:  j       3b
2:  ret
