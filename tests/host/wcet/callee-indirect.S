/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* That the call of middle does not lead to out is known only from the targets
 * of its indirect call.
 */
    .globl start, out
start:
    beqz    a0, 1f
    jal     middle
    ret
1:  addi    a1, a1, 1
out:
    ret
middle:
    mv      s0, ra
call:
    jalr    a2
    mv      ra, s0
    ret
leaf:
    ret
