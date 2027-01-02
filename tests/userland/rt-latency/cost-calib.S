/*
 * RTMux is freely redistributable under the Apache License. See the file
 * "LICENSE" for information on usage and redistribution of this file.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* The timed code of cost-calib.c.
 *
 * Uncompressed and unrelaxed, so the instructions are those written here and a
 * count of them is a difference of labels. Everything runs at least twice
 * between two reads of instret and only the last pass is kept: the first one
 * loads the caches and TLBs again that an earlier interrupt emptied.
 *
 * The C906 issues in order. An instruction that reads the result of a load
 * therefore holds back the rdcycle behind it until the load is done; the
 * `add t2, t1, zero` in both brackets is there for that.
 */

#include "cost-calib.h"

    .option norvc
    .option norelax
    .text

/* void name(const uint64_t arg[4], struct calib_raw *out)
 *
 * a2 to a5 are the arguments. t0 to t2 are free for the code of a probe.
 * With own_end the body reads the end stamp t6 itself.
 */
.macro PROBE cls, name, body, setup="", empty="", adjust=0, own_end=0
    .balign 64
    .globl  calib_\name
    .type   calib_\name, @function
calib_\name:
    ld      a2, 0(a0)
    ld      a3, 8(a0)
    ld      a4, 16(a0)
    ld      a5, 24(a0)
    mv      a0, ra
    li      a7, 2
    rdinstret a6
calib_\name\()_top:
    rdcycle t3
    \empty
    rdcycle t4
    \setup
    rdcycle t5
    \body
    .if \own_end == 0
    rdcycle t6
    .endif
    addi    a7, a7, -1
    beqz    a7, 99f
calib_\name\()_last:
    j       calib_\name\()_top
99: rdinstret t0
    sub     t0, t0, a6
    sub     t3, t4, t3
    sub     t5, t6, t5
    sd      t3, 0(a1)
    sd      t5, 8(a1)
    sd      t0, 16(a1)
    sd      t2, 24(a1)
    jr      a0
    .size   calib_\name, . - calib_\name

    .pushsection .rodata.calib_names, "a"
98: .asciz  "\name"
    .popsection
    .pushsection .rodata.calib_probes, "a"
    .dword  calib_\name, 98b, calib_\name\()_top, calib_\name\()_last
    .word   \cls, \adjust
    .popsection
.endm

.macro BLOCK cls, name, insn, count=CALIB_BLOCK
    PROBE \cls, \name, ".rept \count; \insn; .endr"
.endm

    .pushsection .rodata.calib_probes, "a"
    .balign 8
    .globl  calib_probes
calib_probes:
    .popsection

/* Each to another line, and to another doubleword of it. */
.macro EIGHT_STORES base
    .irp    at, 0, 72, 144, 216, 288, 360, 432, 504
    sd      a3, \base + \at(a2)
    .endr
.endm

/* A block holds one instruction only, so that its average hides no slower one.
 * Each ALU and multiply instruction waits for the one before it.
 */
    BLOCK CALIB_ALU, alu_add, "add t1, t1, a2"
    BLOCK CALIB_ALU, alu_addw, "addw t1, t1, a2"
    BLOCK CALIB_ALU, alu_addi, "addi t1, t1, 1"
    BLOCK CALIB_ALU, alu_addiw, "addiw t1, t1, 1"
    BLOCK CALIB_ALU, alu_sub, "sub t1, t1, a2"
    BLOCK CALIB_ALU, alu_subw, "subw t1, t1, a2"
    BLOCK CALIB_ALU, alu_lui, "lui t1, 0x12345"
    BLOCK CALIB_ALU, alu_auipc, "auipc t1, 0x12345"
    BLOCK CALIB_ALU, alu_slt, "slt t1, t1, a2"
    BLOCK CALIB_ALU, alu_sltu, "sltu t1, t1, a2"
    BLOCK CALIB_ALU, alu_slti, "slti t1, t1, 5"
    BLOCK CALIB_ALU, alu_sltiu, "sltiu t1, t1, 5"
    BLOCK CALIB_ALU, alu_xor, "xor t1, t1, a2"
    BLOCK CALIB_ALU, alu_xori, "xori t1, t1, 0x55"
    BLOCK CALIB_ALU, alu_or, "or t1, t1, a2"
    BLOCK CALIB_ALU, alu_ori, "ori t1, t1, 0x55"
    BLOCK CALIB_ALU, alu_and, "and t1, t1, a2"
    BLOCK CALIB_ALU, alu_andi, "andi t1, t1, 0x55"
    BLOCK CALIB_ALU, alu_sll, "sll t1, t1, a2"
    BLOCK CALIB_ALU, alu_slli, "slli t1, t1, 3"
    BLOCK CALIB_ALU, alu_sllw, "sllw t1, t1, a2"
    BLOCK CALIB_ALU, alu_slliw, "slliw t1, t1, 3"
    BLOCK CALIB_ALU, alu_srl, "srl t1, t1, a2"
    BLOCK CALIB_ALU, alu_srli, "srli t1, t1, 3"
    BLOCK CALIB_ALU, alu_srlw, "srlw t1, t1, a2"
    BLOCK CALIB_ALU, alu_srliw, "srliw t1, t1, 3"
    BLOCK CALIB_ALU, alu_sra, "sra t1, t1, a2"
    BLOCK CALIB_ALU, alu_srai, "srai t1, t1, 3"
    BLOCK CALIB_ALU, alu_sraw, "sraw t1, t1, a2"
    BLOCK CALIB_ALU, alu_sraiw, "sraiw t1, t1, 3"

/* ld follows a pointer to itself. The others load 0 and add it to the address,
 * so their blocks are 1000 pairs, and a load of them is charged one add more.
 * fld has no such chain: what it costs to wait for its result is not measured.
 */
    BLOCK CALIB_LOAD, load_ld, "ld a2, 0(a2)"
    BLOCK CALIB_LOAD, load_lw, "lw t1, 0(a3); add a3, a3, t1"
    BLOCK CALIB_LOAD, load_lwu, "lwu t1, 0(a3); add a3, a3, t1"
    BLOCK CALIB_LOAD, load_lh, "lh t1, 0(a3); add a3, a3, t1"
    BLOCK CALIB_LOAD, load_lhu, "lhu t1, 0(a3); add a3, a3, t1"
    BLOCK CALIB_LOAD, load_lb, "lb t1, 0(a3); add a3, a3, t1"
    BLOCK CALIB_LOAD, load_lbu, "lbu t1, 0(a3); add a3, a3, t1"
    BLOCK CALIB_LOAD, load_fld, "fld ft0, 0(a3)"

    BLOCK CALIB_STORE, store_sd, "sd a3, 0(a2)"
    BLOCK CALIB_STORE, store_sw, "sw a3, 0(a2)"
    BLOCK CALIB_STORE, store_sh, "sh a3, 0(a2)"
    BLOCK CALIB_STORE, store_sb, "sb a3, 0(a2)"
    BLOCK CALIB_STORE, store_fsd, "fsd ft0, 0(a2)"
/* Another doubleword each time, which a store buffer can not merge into one. */
    PROBE CALIB_STORE, store_lines, ".rept 125; EIGHT_STORES 0; .endr"

/* The operands stay odd, or wide through the or, so no early end of a multiplier
 * goes unnoticed. A mulh is charged the or as well.
 */
.macro MUL_PROBE name, insn, count=CALIB_BLOCK
    PROBE CALIB_MUL, \name, ".rept \count; \insn; .endr", "mv t1, a3"
.endm
    MUL_PROBE mul_mul, "mul t1, t1, a2"
    MUL_PROBE mul_mulw, "mulw t1, t1, a2"
    MUL_PROBE mul_mulh, "mulh t1, t1, a2; or t1, t1, a3"
    MUL_PROBE mul_mulhu, "mulhu t1, t1, a2; or t1, t1, a3"
    MUL_PROBE mul_mulhsu, "mulhsu t1, t1, a2; or t1, t1, a3"

/* Two pairs of operands in turn, or a divider could give the last result again. */
    BLOCK CALIB_DIV, div_div, "div t1, a2, a3; div t2, a4, a5", 500
    BLOCK CALIB_DIV, div_divu, "divu t1, a2, a3; divu t2, a4, a5", 500
    BLOCK CALIB_DIV, div_rem, "rem t1, a2, a3; rem t2, a4, a5", 500
    BLOCK CALIB_DIV, div_remu, "remu t1, a2, a3; remu t2, a4, a5", 500
    BLOCK CALIB_DIV, div_divw, "divw t1, a2, a3; divw t2, a4, a5", 500
    BLOCK CALIB_DIV, div_divuw, "divuw t1, a2, a3; divuw t2, a4, a5", 500
    BLOCK CALIB_DIV, div_remw, "remw t1, a2, a3; remw t2, a4, a5", 500
    BLOCK CALIB_DIV, div_remuw, "remuw t1, a2, a3; remuw t2, a4, a5", 500

/* Every kind that the kernel has, each with the strongest ordering. */
    BLOCK CALIB_AMO, amo_add_w, "amoadd.w.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_add_d, "amoadd.d.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_swap_w, "amoswap.w.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_swap_d, "amoswap.d.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_or_w, "amoor.w.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_or_d, "amoor.d.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_and_w, "amoand.w.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_and_d, "amoand.d.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_xor_d, "amoxor.d.aqrl t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_add_w_plain, "amoadd.w t1, t1, (a2)"
    BLOCK CALIB_AMO, amo_add_d_plain, "amoadd.d t1, t1, (a2)"

/* t2 is the result of the last SC. */
    BLOCK CALIB_LRSC, lrsc_d, "lr.d t1, (a2); sc.d t2, a3, (a2)", 500
    BLOCK CALIB_LRSC, lrsc_w, "lr.w t1, (a2); sc.w t2, a3, (a2)", 500
    BLOCK CALIB_LRSC, lrsc_d_aqrl, "lr.d.aqrl t1, (a2); sc.d.aqrl t2, a3, (a2)", 500
    BLOCK CALIB_LRSC, lrsc_w_aqrl, "lr.w.aqrl t1, (a2); sc.w.aqrl t2, a3, (a2)", 500

/* The block of the specification has nothing for its fences to wait for, so its
 * average is a lower figure than that of a fence behind stores.
 */
    BLOCK CALIB_FENCE_BLOCK, fence_block_rw_rw, "fence rw, rw"
    BLOCK CALIB_FENCE_BLOCK, fence_block_r_rw, "fence r, rw"
    BLOCK CALIB_FENCE_BLOCK, fence_block_rw_w, "fence rw, w"
    BLOCK CALIB_FENCE_BLOCK, fence_block_iorw, "fence iorw, iorw"

/* 16 stores to 16 lines, then the fence. */
.macro FENCE_PROBE name, insn
    PROBE CALIB_FENCE, \name, "\insn", \
        "fence rw, rw; EIGHT_STORES 0; EIGHT_STORES 512"
.endm
    FENCE_PROBE fence_rw_rw, "fence rw, rw"
    FENCE_PROBE fence_r_rw, "fence r, rw"
    FENCE_PROBE fence_rw_w, "fence rw, w"
    FENCE_PROBE fence_o_o, "fence o, o"
    FENCE_PROBE fence_iorw, "fence iorw, iorw"

/* One control transfer whose target comes from random bits in a2, which no
 * predictor can know. Both ways of the branch run as many instructions, and the
 * eight targets of a jump are in one line, which the first pass has loaded.
 */
    PROBE CALIB_BRANCH, branch_cond, \
        "bnez t1, 5f; rdcycle t6; j 6f; 5: rdcycle t6; j 6f; 6:", \
        "andi t1, a2, 1; srli a2, a2, 1; fence rw, rw", adjust=-2, own_end=1

.macro JUMP_PROBE name, insn, before=""
    PROBE CALIB_BRANCH, \name, "\insn; 6:", \
        "lla t2, calib_targets; andi t1, a2, 7; slli t1, t1, 3; add t1, t1, t2; srli a2, a2, 3; lla t2, 6f; \before; fence rw, rw", \
        adjust=2, own_end=1
.endm
    JUMP_PROBE branch_jump, "jr t1"
    JUMP_PROBE branch_call, "jalr ra, 0(t1)"
/* A return that does not go behind the last call. */
    JUMP_PROBE branch_ret, "ret", "jal ra, 7f; 7: mv ra, t1"

    .balign 64
calib_targets:
    .rept 8
    rdcycle t6
    jr      t2
    .endr

    PROBE CALIB_CSR_CYCLE, csr_cycle, "rdcycle t1; add t2, t1, zero", \
        "fence rw, rw", "add t2, t1, zero"
    PROBE CALIB_CSR_TIME, csr_time, "rdtime t1; add t2, t1, zero", \
        "fence rw, rw", "add t2, t1, zero"
    PROBE CALIB_CSR_FCSR, csr_fcsr_read, "csrr t1, fcsr; add t2, t1, zero", \
        "fence rw, rw", "add t2, t1, zero"
    PROBE CALIB_CSR_FCSR, csr_fcsr_write, "csrw fcsr, zero; add t2, t1, zero", \
        "fence rw, rw", "add t2, t1, zero"

/* A store to a device can wait in a buffer. The fence makes the sample last
 * until it has left the core, and is in the empty bracket, too.
 */
    PROBE CALIB_MMIO_READ, mmio_read, "lw t1, 0(a2); add t2, t1, zero", \
        "fence iorw, iorw", "add t2, t1, zero"
    PROBE CALIB_MMIO_WRITE, mmio_write, "sw a3, 0(a2); fence iorw, iorw", \
        "fence iorw, iorw", "fence iorw, iorw"

    .pushsection .rodata.calib_probes, "a"
    .globl  calib_probes_end
calib_probes_end:
    .popsection

/* void *chase(void *p, struct calib_step *out, long n, long flush) */
.macro CHASE name, dirty
    .balign 64
    .globl  \name
    .type   \name, @function
\name:
1:  ld      t0, 0(a0)
    .if \dirty
    sd      a0, 8(a0)
    .endif
    mv      a0, t0
    addi    a3, a3, -1
    bnez    a3, 1b
    .balign 64
2:  rdinstret a4
    li      a5, 2
    .globl  \name\()_top, \name\()_last
\name\()_top:
    mv      t0, a0
    fence   rw, rw
    csrr    a6, hpmcounter4
    rdcycle t1
    ld      a0, 0(t0)
    add     t2, a0, zero
    rdcycle t3
    csrr    a7, hpmcounter4
    rdcycle t4
    ld      t2, 0(t0)
    add     t2, t2, zero
    rdcycle t5
    .if \dirty
    sd      t0, 8(t0)
    .endif
    addi    a5, a5, -1
    bnez    a5, \name\()_top
\name\()_last:
    rdinstret t6
    sub     t3, t3, t1
    sub     t5, t5, t4
    sub     a7, a7, a6
    sub     t6, t6, a4
    sw      t3, 0(a1)
    sw      t5, 4(a1)
    sw      a7, 8(a1)
    sw      t6, 12(a1)
    addi    a1, a1, 16
    addi    a2, a2, -1
    bnez    a2, 2b
    ret
    .size   \name, . - \name
.endm
    CHASE   calib_chase_clean, 0
    CHASE   calib_chase_dirty, 1

/* void name(sweep, page, out, lines)
 *
 * The first pass loads the code: one line of the sweep, and the page of the
 * sweep as the target. Between the sweep and the two loads there is no other
 * access, so the page table entries that the sweep evicted are still out. The
 * dirty one leaves modified lines for the walk and the loads to evict.
 */
.macro WALK name, dirty
    .balign 64
    .globl  \name
    .type   \name, @function
\name:
    .globl  \name\()_start, \name\()_end
\name\()_start:
    rdinstret a4
    li      a5, 2
    mv      a6, a0
    li      t6, 1
1:  mv      t0, a0
\name\()_sweep:
    ld      t1, 0(t0)
    .if \dirty
    sd      t1, 8(t0)
    .endif
    addi    t0, t0, CALIB_LINE
    addi    t6, t6, -1
    bnez    t6, \name\()_sweep
    add     t1, t1, zero
    fence   rw, rw
    csrr    a7, hpmcounter4
    rdcycle t2
    ld      t1, 0(a6)
    add     t1, t1, zero
    rdcycle t3
    csrr    t4, hpmcounter4
    rdcycle t5
    ld      t1, CALIB_Y(a6)
    add     t1, t1, zero
    rdcycle t6
    csrr    t0, hpmcounter4
    addi    a5, a5, -1
    beqz    a5, 2f
    mv      t6, a3
    mv      a6, a1
    j       1b
2:
\name\()_end:
    rdinstret t1
    sub     t3, t3, t2
    sub     t6, t6, t5
    sub     t0, t0, t4
    sub     t4, t4, a7
    sub     t1, t1, a4
    sd      t3, 0(a2)
    sd      t6, 8(a2)
    sd      t4, 16(a2)
    sd      t0, 24(a2)
    sd      t1, 32(a2)
    ret
    .size   \name, . - \name
.endm
    WALK    calib_walk_clean, 0
    WALK    calib_walk_dirty, 1

/* void calib_fetch(primer, slot, out)
 *
 * The primer is a line in the page of the slot: it loads the translation, and
 * is where a target predictor expects the next jump to go.
 */
    .balign 64
    .globl  calib_fetch
    .type   calib_fetch, @function
calib_fetch:
    rdinstret a4
    li      a5, 3
    .globl  calib_fetch_top, calib_fetch_last
calib_fetch_top:
    fence   rw, rw
    csrr    a6, hpmcounter3
    rdcycle t1
    jalr    t0, 0(a0)
    csrr    a7, hpmcounter3
    mv      t3, t4
    sub     t4, t2, t1
    mv      t5, t6
    sub     t6, a7, a6
    mv      a0, a1
    addi    a5, a5, -1
    bnez    a5, calib_fetch_top
calib_fetch_last:
    rdinstret t0
    sub     t0, t0, a4
    sd      t3, 0(a2)
    sd      t4, 8(a2)
    sd      t5, 16(a2)
    sd      t0, 24(a2)
    ret
    .size   calib_fetch, . - calib_fetch

    .balign 64
    .globl  calib_slot
calib_slot:
    rdcycle t2
    jr      t0
    .balign 64

/* long lrsc(uint64_t *cell, long n, uint64_t *instret) */
.macro LRSC name, width
    .balign 64
    .globl  \name
    .type   \name, @function
\name:
    li      a5, 0
    mv      a6, a1
    rdinstret a3
1:  lr.\width t1, (a0)
    sc.\width t2, a6, (a0)
    snez    t2, t2
    add     a5, a5, t2
    addi    a1, a1, -1
    bnez    a1, 1b
    rdinstret a4
    sub     a4, a4, a3
    sd      a4, 0(a2)
    mv      a0, a5
    ret
    .size   \name, . - \name
.endm
    LRSC    calib_count_d, d
    LRSC    calib_count_w, w

    .section .note.GNU-stack, "", @progbits
