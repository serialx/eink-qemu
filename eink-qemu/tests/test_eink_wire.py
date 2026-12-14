"""Exercise the panel FIFO observer with command and data transfers from bare guests."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SUFFIX = {"darwin": "dylib", "win32": "dll"}.get(sys.platform, "so")

C3 = """
.global _start
_start:
    li t0, 0x60004000
    li t1, 0x60024000
    li t2, 1 << 21
    sw t2, 4(t0)
    li t2, (1 << 21) | (1 << 4)
    sw t2, 0x20(t0)
    li t2, 1 << 21
    sw t2, 12(t0)
    li t3, 15
    sw t3, 0x1c(t1)
    li t3, 0x1234
    sw t3, 0x98(t1)
    li t3, 1 << 24
    sw t3, 0(t1)
1:  lw t4, 0(t1)
    and t4, t4, t3
    bnez t4, 1b
    li t4, 1 << 4
    sw t4, 8(t0)
    li t4, 7
    sw t4, 0x1c(t1)
    li t4, 0xab
    sw t4, 0x98(t1)
    sw t3, 0(t1)
2:  lw t4, 0(t1)
    and t4, t4, t3
    bnez t4, 2b
    sw t2, 8(t0)
    li a0, 0x18
    li a1, 0x20026
    .balign 16
    slli zero, zero, 31
    ebreak
    srai zero, zero, 7
"""

S3 = """
.global _start
_start:
    movi a4, 0x60004000
    movi a5, 0x60024000
    movi a6, 1 << 13
    s32i a6, a4, 4
    movi a7, (1 << 13) | (1 << 18)
    s32i a7, a4, 0x20
    s32i a6, a4, 12
    movi a7, 15
    s32i a7, a5, 0x1c
    movi a7, 0x1234
    s32i a7, a5, 0x98
    movi a7, 1 << 24
    s32i a7, a5, 0
1:  l32i a8, a5, 0
    bbsi a8, 24, 1b
    movi a8, 1 << 18
    s32i a8, a4, 8
    movi a8, 7
    s32i a8, a5, 0x1c
    movi a8, 0xab
    s32i a8, a5, 0x98
    s32i a7, a5, 0
2:  l32i a8, a5, 0
    bbsi a8, 24, 2b
    s32i a6, a4, 8
    movi a2, 1
    movi a3, 0
    simcall
"""


# C3 fragments for the cases the observer must refuse.
C3_SELECT = """
.global _start
_start:
    li t0, 0x60004000
    li t1, 0x60024000
    li t2, 1 << 21
    sw t2, 4(t0)
    li t3, (1 << 21) | (1 << 4)
    sw t3, 0x20(t0)
    sw t2, 12(t0)
    li t3, 1 << 24
"""
C3_SEND = """
    li t4, {bits} - 1
    sw t4, 0x1c(t1)
    li t4, 0x34
    sw t4, 0x98(t1)
    sw t3, 0(t1)
"""
C3_POLL = """
1:  lw t4, 0(t1)
    and t4, t4, t3
    bnez t4, 1b
"""
C3_RELEASE = """
    sw t2, 8(t0)
"""
C3_EXIT = """
    li a0, 0x18
    li a1, 0x20026
    .balign 16
    slli zero, zero, 31
    ebreak
    srai zero, zero, 7
"""
C3_REJECTED = {
    # CS rises while the transfer is still on the wire.
    "GPIO changed before completion":
        C3_SELECT + C3_SEND.format(bits=8) + C3_RELEASE,
    # A second launch reuses the FIFO word the first one consumed.
    "stale FIFO word":
        C3_SELECT + C3_SEND.format(bits=8) + C3_POLL + "    sw t3, 0(t1)\n" + C3_POLL + C3_RELEASE,
    # A second launch before the first has completed.
    "launch before completion":
        C3_SELECT + C3_SEND.format(bits=8) + "    sw t3, 0(t1)\n" + C3_POLL + C3_RELEASE,
    # Transfers the observer cannot reconstruct: DMA and partial bytes.
    "unsupported SPI transfer":
        C3_SELECT + "    li t4, 1 << 28\n    sw t4, 0x30(t1)\n" + C3_SEND.format(bits=8) + C3_POLL + C3_RELEASE,
    "unsupported SPI transfer ":
        C3_SELECT + C3_SEND.format(bits=12) + C3_POLL + C3_RELEASE,
}


class WireTrace(unittest.TestCase):
    def capture(self, arch, machine, source, compiler, flags):
        qemu = Path(os.environ.get("QEMU_" + arch.upper(), ROOT / f"build/qemu-system-{arch}"))
        plugin = qemu.parent / f"contrib/plugins/libeink-wire.{SUFFIX}"
        cc = shutil.which(os.environ.get(arch.upper() + "_CC", compiler))
        if not cc or not plugin.exists():
            self.skipTest(f"requires {arch} compiler and native plugin build")
        with tempfile.TemporaryDirectory() as directory:
            elf = Path(directory) / "send.elf"
            trace = Path(directory) / "wire.txt"
            subprocess.run([cc, *flags, "-x", "assembler", "-", "-nostdlib",
                            "-Wl,-Ttext=0x40380000", "-Wl,-e,_start", "-o", elf],
                           input=source, text=True, check=True)
            subprocess.run([qemu, "-L", ROOT / "pc-bios", "-machine", machine,
                            "-kernel", elf, "-display", "none", "-nic", "none",
                            "-serial", "none", "-monitor", "none", "-semihosting",
                            "-icount", "shift=0,sleep=off", "-plugin", f"{plugin},out={trace}"],
                           check=True, capture_output=True, timeout=15)
            records = trace.read_text().splitlines()
        # Some direct kernel loaders bypass the ROM reset vector.
        if records and records[0] == "RESET":
            records.pop(0)
        return records

    def check_transfer(self, arch, machine, source, compiler, flags):
        digest = hashlib.sha256(bytes.fromhex("0034 0012 01ab")).hexdigest()
        self.assertEqual(self.capture(arch, machine, source, compiler, flags),
                         [f"3412 3 {digest}", "END"])

    def c3(self, source):
        return self.capture("riscv32", "x3", source + C3_EXIT, "riscv32-esp-elf-gcc",
                            ["-march=rv32im", "-mabi=ilp32"])

    def test_x3(self):
        self.check_transfer("riscv32", "x3", C3, "riscv32-esp-elf-gcc",
                            ["-march=rv32im", "-mabi=ilp32"])

    def test_x4(self):
        self.check_transfer("riscv32", "x4", C3, "riscv32-esp-elf-gcc",
                            ["-march=rv32im", "-mabi=ilp32"])

    def test_x4pro(self):
        self.check_transfer("xtensa", "x4pro", S3, "xtensa-esp32s3-elf-gcc",
                            ["-mtext-section-literals"])

    def test_rejected_captures_never_end_cleanly(self):
        for reason, source in C3_REJECTED.items():
            with self.subTest(reason=reason.strip()):
                self.assertEqual(self.c3(source),
                                 ["INVALID " + reason.strip(), "INCOMPLETE"])

    def test_empty_interval_is_recorded(self):
        empty = hashlib.sha256(b"").hexdigest()
        self.assertEqual(self.c3(C3_SELECT + C3_RELEASE), [f"- 0 {empty}", "END"])

    def test_panel_left_selected_is_incomplete(self):
        self.assertEqual(self.c3(C3_SELECT + C3_SEND.format(bits=8) + C3_POLL),
                         ["INCOMPLETE"])
