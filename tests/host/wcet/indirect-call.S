/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* The target comes from memory. */
    .globl start
start:
    ld      t0, 0(a0)
    jr      t0
