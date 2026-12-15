# SPDX-License-Identifier: GPL-2.0-or-later
"""C3 flash timing with an IRAM guest and two mapped flash pages."""
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
QEMU = Path(os.environ.get('QEMU_RISCV32', ROOT / 'build/qemu-system-riscv32'))
CC = shutil.which(os.environ.get('RISCV32_CC', 'riscv32-esp-elf-gcc'))


@unittest.skipUnless(QEMU.exists() and CC, 'requires QEMU and RISCV32_CC')
class C3Flash(unittest.TestCase):
    def measure(self, machine, single=False, guest="c3-flash.S", length=18):
        with tempfile.TemporaryDirectory() as directory:
            elf = Path(directory) / 'probe.elf'
            flash = Path(directory) / 'flash.bin'
            subprocess.run([CC, '-march=rv32imc_zicsr', '-mabi=ilp32',
                            '-nostdlib', '-Wl,-Ttext=0x40380000',
                            '-o', elf, Path(__file__).with_name(guest)],
                           check=True, capture_output=True)
            card = Path(directory) / 'sd.img'
            with card.open('wb') as f:
                f.truncate(64 << 20)
            with flash.open('wb') as f:
                f.seek(30)
                f.write(bytes.fromhex('67800000'))  # ret across a line
                f.seek(92)
                f.write(bytes.fromhex('67800000') * 2)
                f.truncate(2 << 20)

            args = [QEMU, '-machine', machine, '-kernel', elf,
                    '-drive', f'file={flash},if=mtd,format=raw',
                    '-drive', f'file={card},if=sd,format=raw',
                    '-nic', 'none', '-icount', 'shift=0,sleep=off',
                    # Hold the PC cost fixed to isolate the line fills.
                    '-global', 'espressif-riscv-cpu.cost-flash-ns=10',
                    '-display', 'none',
                    '-serial', 'null', '-monitor', 'none',
                    '-chardev', 'stdio,id=cdc,mux=off', '-global',
                    'driver=misc.esp32s3.usb_serial_jtag,'
                    'property=chardev,value=cdc']
            if single:
                args.extend(['-accel', 'tcg,one-insn-per-tb=on'])
            with subprocess.Popen(args, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                data = bytearray()
                try:
                    while len(data) < length:
                        if not select.select([proc.stdout], [], [], 5)[0]:
                            break
                        block = os.read(proc.stdout.fileno(), length)
                        if not block:
                            break
                        data.extend(block)
                finally:
                    proc.terminate()
                    _, err = proc.communicate(timeout=5)
            self.assertEqual(len(data), length, (data, err))
            self.assertEqual(data[-1], 0x7e)
            return data[:-1]

    def test_cycles(self):
        off = self.measure('x3')
        self.assertEqual(off, self.measure('x3,flash-miss-ns=0'))
        for machine, single in [('x3', False), ('x4', True)]:
            on = self.measure(machine + ',flash-miss-ns=500,'
                              'flash-miss-10mhz-ns=750', single)
            # The ESP counter reports 160 MHz ticks at both CPU rates.
            self.assertEqual([(b - a) & 255 for a, b in zip(off, on)],
                             [80, 0, 0, 80, 160, 0, 80, 80, 80, 80,
                              0, 80, 0, 0, 0, 120, 0])

    def test_clocked_fills(self):
        off = self.measure('x4,cpu-cycle=on')
        on = self.measure('x4,cpu-cycle=on,flash-miss-ns=500')
        # A 500 ns fill at reset (80 MHz), then 15000 ns at 10 MHz.
        self.assertAlmostEqual(on[0] - off[0], 40, delta=1)
        self.assertAlmostEqual(on[-2] - off[-2], 150, delta=1)
        self.assertAlmostEqual(on[-1] - off[-1], 0, delta=1)

    def test_refill_overlap(self):
        for single in (False, True):
            off, on = [self.measure('x3,cpu-cycle=on,flash-miss-ns=' + cost,
                                    single, 'c3-refill.S', 7)
                       for cost in ('0', '500')]
            # At 500 ns, D/I first words take 27/35 cycles, service takes 84.
            for i, expected in enumerate([27, 111, 27, 84, 119, 0]):
                with self.subTest(single=single, sample=i):
                    error = (on[i] - off[i] - expected + 128) % 256 - 128
                    self.assertLessEqual(abs(error), 2)

    def test_cpu_cycles(self):
        data = self.measure('x3,cpu-cycle=on', guest='c3-cycle.S', length=11)
        # CSR reads straddle the nanosecond clock's rounding boundary.
        expected = [65, 65, 113, 97, 102, 33, 49, 33, 65, 65]
        for index, (actual, cycles) in enumerate(zip(data, expected)):
            with self.subTest(index=index):
                self.assertAlmostEqual(actual, cycles, delta=1)
