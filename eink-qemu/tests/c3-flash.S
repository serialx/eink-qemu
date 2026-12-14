/* SPDX-License-Identifier: GPL-2.0-or-later */
/* IRAM harness. Each byte is the low byte of elapsed cycles on the C3. */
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
.macro sample offset
    begin
    lw a0, \offset(s1)
    report
.endm
_start:
    li s0, 0x600c4000
    li s1, 0x3c000000
    li s2, 0x600c5000
    li s3, 1
    li s4, 0x60043000
    sw zero, 0(s2)
    sw s3, 0(s0)
    sample 64
    sample 64
    sw zero, 0(s0)
    sw s3, 0(s0)
    sample 64
    addi t2, s1, 64
    sw t2, 0x2c(s0)
    sw s3, 0x30(s0)
    sw s3, 0x28(s0)
    sample 64
    li s5, 0x4200001e
    begin
    jalr ra, 0(s5)
    report
    begin
    jalr ra, 0(s5)
    report
    sample 0
    sample 32
    sw s3, 0(s2)
    sample 64
    sw zero, 0x30(s0)
    sw s3, 0x28(s0)
    sample 64
    /* Nine lines with identical index bits evict the first line. */
    li t2, 0x3c000080
    li t3, 8
    li t4, 2048
1:  lw zero, 0(t2)
    add t2, t2, t4
    addi t3, t3, -1
    bnez t3, 1b
    sample 128
    /* A hit on the oldest way must not protect it from FIFO eviction. */
    lw zero, 0(t2)
    sample 128
    sample 128
    /* Filling the set did not evict the neighboring set. */
    sample 64
    /* XTAL / 4 changes CPU timing without clearing resident lines. */
    li t2, 0x600c0000
    li t3, 3
    sw t3, 0x58(t2)
    sample 64
    sample 192
    sample 192
    li t0, 0x7e
    sw t0, 0(s4)
1:  j 1b
