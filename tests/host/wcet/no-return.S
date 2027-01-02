/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* fixup never returns, whatever its name says. What follows its call is the next
 * function, which calls start again; that is no recursion of start.
 */
    .globl start
start:
    beqz    a0, 1f
    bnez    a1, 1f
    jal     fixup
next:
    jal     start
    ret
1:  ret
fixup:
    jal     spin
    ret
spin:
    j       spin
