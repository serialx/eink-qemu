/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Return the low byte of each elapsed cycle count through USB serial. */
.option norvc
.global _start
.macro begin
    csrr t0, 0x7e2
.endm
.macro report
    csrr t1, 0x7e2
    sub t1, t1, t0
    sw t1, 0(s4)
.endm
.macro baseline
    begin
    .rept 64
    addi a0, a0, 1
    .endr
    report
.endm
_start:
    li s4, 0x60043000
    li s0, 0x600c0000
    li s1, 0x3fc90000
    li s2, 1
    li s3, 13
    baseline
    sw s2, 8(s0) /* PLL 160 MHz */
    baseline
    begin
    .option rvc
    .rept 16
    c.addi a0, 1
    c.bnez a0, 1f
1:  c.beqz a0, 2f
2:  c.j 3f
3:
    .endr
    .option norvc
    report
    begin
    .rept 16
    mul a1, a0, s3
    mulhu a1, a0, s3
    .endr
    report
    begin
    divu a1, zero, s3
    rem a1, s2, s3
    div a1, s3, zero
    li a1, -1
    remu a1, s3, a1
    report
    begin
    .rept 16
    lw a1, 1(s1)
    .endr
    report
    begin
    .rept 16
    lw a1, 0(s1)
    addi a1, a1, 1
    .endr
    report
    begin
    .rept 16
    lw a1, 0x30(s0)
    .endr
    report
    li t2, 3
    sw t2, 0x58(s0) /* XTAL / 4 */
    baseline
    li t2, 0x400
    sw t2, 0x58(s0)
    baseline
    li t0, 0x7e
    sw t0, 0(s4)
1:  j 1b
