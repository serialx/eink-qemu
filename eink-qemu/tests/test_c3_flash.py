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
    def test_cycles(self):
        with tempfile.TemporaryDirectory() as directory:
            elf = Path(directory) / 'probe.elf'
            flash = Path(directory) / 'flash.bin'
            subprocess.run([CC, '-march=rv32imc_zicsr', '-mabi=ilp32',
                            '-nostdlib', '-Wl,-Ttext=0x40380000',
                            '-o', elf, Path(__file__).with_name('c3-flash.S')],
                           check=True, capture_output=True)
            card = Path(directory) / 'sd.img'
            with card.open('wb') as f:
                f.truncate(64 << 20)
            with flash.open('wb') as f:
                f.seek(30)
                f.write(bytes.fromhex('67800000'))  # ret across a line
                f.truncate(2 << 20)

            def measure(machine, single=False):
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
                        while len(data) < 18:
                            if not select.select([proc.stdout], [], [], 5)[0]:
                                break
                            block = os.read(proc.stdout.fileno(), 18)
                            if not block:
                                break
                            data.extend(block)
                    finally:
                        proc.terminate()
                        _, err = proc.communicate(timeout=5)
                self.assertEqual(len(data), 18, (data, err))
                self.assertEqual(data[-1], 0x7e)
                return data[:-1]

            off = measure('x3')
            self.assertEqual(off, measure('x3,flash-miss-ns=0'))
            for machine, single in [('x3', False), ('x4', True)]:
                on = measure(machine + ',flash-miss-ns=500,'
                             'flash-miss-10mhz-ns=750', single)
                # The ESP counter reports 160 MHz ticks at both CPU rates.
                self.assertEqual([(b - a) & 255 for a, b in zip(off, on)],
                                 [80, 0, 0, 80, 160, 0, 80, 80, 80, 80,
                                  0, 80, 0, 0, 0, 120, 0])
