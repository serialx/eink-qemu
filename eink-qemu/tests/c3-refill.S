/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Compare isolated, back-to-back and late-word requests at 160 MHz. */
.option norvc
.global _start
.macro begin
    .rept 128
    nop
    .endr
    csrr t0, 0x7e2
.endm
.macro report
    csrr t1, 0x7e2
    sub t1, t1, t0
    sw t1, 0(s4)
.endm
_start:
    li s0, 0x600c4000
    li s1, 0x3c000000
    li s2, 0x600c5000
    li s3, 1
    li s4, 0x60043000
    li s5, 0x600c0000
    sw zero, 0(s2)
    sw s3, 0(s0)
    sw s3, 8(s5)
    begin
    lw zero, 0(s1)
    report
    begin
    lw zero, 32(s1)
    lw zero, 64(s1)
    report
    begin
    lw zero, 96(s1)
    report
    begin
    lw zero, 156(s1)
    report
    /* A return at byte 28 also brings in the line at byte 32. */
    li s6, 0x4200005c
    begin
    jalr ra, 0(s6)
    report
    begin
    jalr ra, 4(s6)
    report
    li t0, 0x7e
    sw t0, 0(s4)
1:  j 1b
