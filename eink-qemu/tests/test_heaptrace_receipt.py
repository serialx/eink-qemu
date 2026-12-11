"""Check the heaptrace stream and completion receipt on a freestanding guest."""
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
QEMU = Path(os.environ.get("QEMU_RISCV32", ROOT / "build/qemu-system-riscv32"))
CC = shutil.which(os.environ.get("RISCV32_CC", "riscv32-esp-elf-gcc"))
SUFFIX = {"darwin": "dylib", "win32": "dll"}.get(sys.platform, "so")
PLUGIN = QEMU.parent / f"contrib/plugins/libheaptrace.{SUFFIX}"

GUEST = """
.global _start, poison_allocated_region, multi_heap_free, multi_heap_realloc
.cfi_sections .debug_frame
_start:
.cfi_startproc
    li a1, 42
    call multi_heap_free
1:  j 1b
poison_allocated_region:
    ret
multi_heap_free:
    ret
multi_heap_realloc:
    ret
.cfi_endproc
"""


@unittest.skipUnless(CC and PLUGIN.exists(), "requires RISC-V compiler and heaptrace build")
class HeapReceipt(unittest.TestCase):
    def test_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            elf = Path(directory) / "guest.elf"
            trace = Path(directory) / "events.bin"
            done = trace.with_suffix(".bin.done")
            subprocess.run([CC, "-x", "assembler", "-", "-march=rv32im", "-mabi=ilp32",
                            "-nostdlib", "-Wl,-Ttext=0x40380000", "-Wl,--no-relax",
                            "-o", elf], input=GUEST, text=True, check=True)
            cmd = [QEMU, "-L", ROOT / "pc-bios", "-M", "x3", "-kernel", elf,
                   "-plugin", f"{PLUGIN},elf={elf},out={trace}", "-display", "none",
                   "-serial", "none", "-monitor", "stdio", "-nic", "none"]
            with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as proc:
                try:
                    until = time.monotonic() + 10
                    while not trace.exists() or trace.stat().st_size < 32:
                        self.assertIsNone(proc.poll())
                        self.assertLess(time.monotonic(), until, "missing guest event")
                        time.sleep(.01)
                    self.assertFalse(done.exists())
                    proc.communicate(b"quit\n", timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(proc.returncode, 0)
            data = trace.read_bytes()
            self.assertEqual(data[:8], b"HTRC\x02\0\0\0")
            kind, frames, ptr, _, _, timestamp = struct.unpack_from("<HHIIIQ", data, 8)
            self.assertEqual((kind, ptr, len(data)), (2, 42, 32 + 4 * frames))
            version, count, digest, start, end = done.read_text().split()
            self.assertEqual((version, count, digest),
                             ("HTRC-DONE-1", "1", hashlib.sha256(data).hexdigest()))
            self.assertLessEqual(int(start), timestamp)
            self.assertLessEqual(timestamp, int(end))
            for stale in (trace, done):
                self.assertNotEqual(subprocess.run(cmd, input=b"quit\n", capture_output=True,
                                                   timeout=10).returncode, 0)
                stale.unlink()
