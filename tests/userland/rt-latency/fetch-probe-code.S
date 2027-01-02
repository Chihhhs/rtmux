/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* Code that fetch-probe.c copies into its pool and runs there.
 *
 * Uncompressed and unrelaxed: the lines and offsets are those written here. All of
 * it is position independent within a page, or within two for the itlb shapes.
 * A target is entered with the return address in t0 and reads cycle into t2 first.
 */

#include "fetch-probe.h"

    .option norvc
    .option norelax
    .text

    .balign FP_PAGE
    .globl  fetch_engine
fetch_engine:
    addi    sp, sp, -48
    sd      ra, 0(sp)
    sd      s0, 8(sp)
    sd      s1, 16(sp)
    sd      s2, 24(sp)
    sd      s3, 32(sp)
    rdinstret s3
    .balign 64
1:  ld      t3, 0(a0)
    ld      a4, 8(a0)
    ld      a5, 16(a0)
    ld      a6, 24(a0)
    ld      a7, 32(a0)
    li      t5, 0
    li      t6, 0
    fence   rw, rw
    csrr    s0, hpmcounter3
    csrr    s1, hpmcounter4
    rdcycle s2
    jalr    t0, 0(t3)
    csrr    t1, hpmcounter3
    csrr    t4, hpmcounter4
    sub     t1, t1, s0
    sub     t4, t4, s1
    sub     t2, t2, s2
    sw      t2, 0(a1)
    sw      t1, 4(a1)
    sw      t4, 8(a1)
    sw      t5, 12(a1)
    sw      t6, 16(a1)
    addi    a0, a0, 40
    addi    a1, a1, 20
    addi    a2, a2, -1
    bnez    a2, 1b
    rdinstret t1
    sub     t1, t1, s3
    sd      t1, 0(a3)
    ld      ra, 0(sp)
    ld      s0, 8(sp)
    ld      s1, 16(sp)
    ld      s2, 24(sp)
    ld      s3, 32(sp)
    addi    sp, sp, 48
    ret

/* a5 turns, for a fill that is under way to end. */
    .balign 64
    .globl  fetch_wait
fetch_wait:
    rdcycle t2
1:  addi    a5, a5, -1
    bnez    a5, 1b
    jr      t0

/* a6 loads or stores from a5 on, a4 bytes apart. */
.macro DATA name, insn
    .balign 64
    .globl  \name
\name:
    rdcycle t2
1:  \insn   0(a5)
    add     a5, a5, a4
    addi    a6, a6, -1
    bnez    a6, 1b
    fence   rw, rw
    jr      t0
.endm
    DATA    fetch_load, "ld t3,"
    DATA    fetch_store, "sd zero,"
    .balign 64
    .globl  fetch_engine_end
fetch_engine_end:

/* One line of the pages that are no shape: a slot in each half. */
    .globl  fetch_slot
fetch_slot:
    .rept   2
    rdcycle t2
    jr      t0
    .balign 32
    .endr

/* FP_DEPTH lines of straight code. Each can be entered at its start. */
.macro SLED
    .rept   FP_DEPTH - 1
    rdcycle t2
    .rept   15
    nop
    .endr
    .endr
    rdcycle t2
    .rept   14
    nop
    .endr
    jr      t0
.endm

/* The divisions hold back what needs t4, which becomes 0. Without them the
 * condition is ready at once.
 */
.macro DELAY n
    .if \n
    li      t4, -1
    li      t3, 3
    .rept   \n
    divu    t1, t4, t3
    or      t4, t4, t1
    .endr
    addi    t4, t4, 1
    .else
    li      t4, 0
    .endif
.endm

/* The right way: four lines that are warm, then the end stamp. y is the time
 * from the stamp in front of the branch.
 */
.macro RIGHT name
    .org    FP_RIGHT * 64
.L\name\()_right:
    .rept   3
    j       . + 64
    .balign 64
    .endr
    rdcycle t6
    sub     t6, t6, t5
    li      t5, 0
    jr      t0
.endm

/* Entry in fetch_shapes, and the start of an image of its own section. */
.macro SHAPE name, pages=1
    .pushsection .rodata.fetch_names, "a"
.L\name\()_name:
    .asciz  "\name"
    .popsection
    .pushsection .rodata.fetch_shapes, "a"
    .dword  .L\name, .L\name\()_name, \pages
    .popsection
    .section .text.fetch_\name, "ax", @progbits
    .balign FP_PAGE
.L\name:
.endm
.macro END_SHAPE
    .org    FP_OLD * 64
    SLED
    .org    FP_PAGE
.endm

    .pushsection .rodata.fetch_shapes, "a"
    .balign 8
    .globl  fetch_shapes
fetch_shapes:
    .popsection

/* The wrong way is the target of a branch, off bytes into the sled. The branch is
 * taken with a5 = 1 and goes the right way with a5 = 0.
 */
.macro TAKEN name, off, delay
    SHAPE   \name
    .org    FP_ENTRY * 64
    rdcycle t2
    DELAY   \delay
    add     t3, a5, t4
    rdcycle t5
    bnez    t3, .L\name\()_sled + \off
    j       .L\name\()_right
    RIGHT   \name
    .org    FP_SLED * 64
.L\name\()_sled:
    SLED
    END_SHAPE
.endm
    TAKEN   taken_0, 0, 0
    TAKEN   taken_60, 60, 0
    TAKEN   taken_0_late, 0, 12
    TAKEN   taken_60_late, 60, 12

/* The wrong way is the code behind insn, which is the last but one instruction of
 * its line. A branch goes the right way with a5 = 1, a jump always, and a jump to
 * a register with the address of the right way in a5.
 */
.macro BEHIND name, delay, insn, operand
    SHAPE   \name
    .org    FP_ENTRY * 64
    rdcycle t2
    DELAY   \delay
    add     t3, a5, t4
    j       .L\name\()_at
    RIGHT   \name
    .org    FP_SLED * 64 + 52
.L\name\()_at:
    rdcycle t5
    \insn   \operand
    nop
    .rept   FP_DEPTH - 2
    rdcycle t2
    .rept   15
    nop
    .endr
    .endr
    rdcycle t2
    .rept   14
    nop
    .endr
    jr      t0
    END_SHAPE
.endm
    BEHIND  behind_branch, 0, bnez, "t3, .Lbehind_branch_right"
    BEHIND  behind_branch_late, 12, bnez, "t3, .Lbehind_branch_late_right"
    BEHIND  behind_jump, 0, j, .Lbehind_jump_right
    BEHIND  behind_jr, 0, jr, t3
    BEHIND  behind_jr_late, 12, jr, t3

/* The wrong way is the code behind a call, where a return is expected to go. It
 * goes to a5 instead.
 */
.macro RETURN name, at, delay
    SHAPE   \name
    .org    FP_ENTRY * 64
    rdcycle t2
    j       .L\name\()_call
    RIGHT   \name
.L\name\()_callee:
    rdcycle t5
    DELAY   \delay
    add     ra, a5, t4
    ret
    .org    \at
.L\name\()_call:
    jal     ra, .L\name\()_callee
    .org    FP_SLED * 64 + 60
    nop
    .org    (FP_SLED + 1) * 64
    .rept   FP_DEPTH - 2
    rdcycle t2
    .rept   15
    nop
    .endr
    .endr
    rdcycle t2
    .rept   14
    nop
    .endr
    jr      t0
    END_SHAPE
.endm
    RETURN  return_60, FP_SLED * 64 + 56, 0
    RETURN  return_60_late, FP_SLED * 64 + 56, 12

/* Two pages whose sleds differ in one instruction: a branch that is always taken,
 * or nothing. A target predictor that compares a part of the address only takes
 * one for the other. Entered at the sled.
 */
.macro ALIAS name, insn, operand
    SHAPE   \name
    .org    FP_SLED * 64
    rdcycle t2
    .rept   13
    nop
    .endr
    \insn   \operand
    nop
    .rept   FP_DEPTH - 2
    rdcycle t2
    .rept   15
    nop
    .endr
    .endr
    rdcycle t2
    .rept   14
    nop
    .endr
    jr      t0
    .org    FP_OLD * 64
.L\name\()_old:
    END_SHAPE
.endm
    ALIAS   alias_branch, beq, "zero, zero, .Lalias_branch_old"
    ALIAS   alias_plain, nop

/* Jumps to a7 and back, and reads event 0x0d around it: y is the time of the jump
 * and x the event. a7 is a landing, in this page or in another.
 */
.macro TIMED_JUMP
    lla     t1, 91f
    csrr    t4, hpmcounter4
    rdcycle t5
    jr      a7
91: csrr    t3, hpmcounter4
    sub     t6, t6, t5
    sub     t5, t3, t4
    jr      t0
.endm
.macro LANDING
    .org    FP_LANDING * 64
    rdcycle t6
    jr      t1
.endm
/* a6 loads as fetch_load makes them, none with a6 = 0. */
.macro LOADS
    beqz    a6, 92f
91: ld      t3, 0(a5)
    add     a5, a5, a4
    addi    a6, a6, -1
    bnez    a6, 91b
92: fence   rw, rw
.endm

    SHAPE   itlb
    .org    FP_ENTRY * 64
    rdcycle t2
    LOADS
    TIMED_JUMP
    LANDING
    .org    FP_PAGE

/* The same with a branch in between whose wrong way is in the next page. It is
 * taken when a7 is odd. The fill and the walk of the wrong way have ended before
 * the jump is timed.
 */
    SHAPE   itlb_wrong, 2
    LANDING
    .org    FP_WRONG_ENTRY * 64
    rdcycle t2
    LOADS
    DELAY   12
    andi    t3, a7, 1
    add     t3, t3, t4
    bnez    t3, .Litlb_wrong_next
    li      t3, FP_SETTLE
1:  addi    t3, t3, -1
    bnez    t3, 1b
    TIMED_JUMP
    .org    FP_PAGE + FP_ENTRY * 64
.Litlb_wrong_next:
    rdcycle t2
    jr      t0
    .org    2 * FP_PAGE

    .pushsection .rodata.fetch_shapes, "a"
    .globl  fetch_shapes_end
fetch_shapes_end:
    .popsection

    .section .note.GNU-stack, "", @progbits
