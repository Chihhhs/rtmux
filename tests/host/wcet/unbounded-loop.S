/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* No row of loops.tsv bounds this list walk. */
    .globl start, turn
start:
turn:
    ld      a0, 0(a0)
    bnez    a0, turn
    ret
