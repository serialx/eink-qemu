# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the APB address and word count left by the ROM at light sleep."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
DMA = 0x6001a000
APB = 0x60034400
RAM = 0x3fce1b0c
WORDS = 250


class StickyRomSave(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_save_last_bank_before_light_sleep(self):
        self.write(0x600c001c, self.read(0x600c001c) | 1)
        for index in (0, WORDS - 1, WORDS):
            self.write(RAM + 4 * index, 0xdeadbeef)
        self.write(DMA + 4, APB)
        self.write(DMA + 8, RAM)
        cfg = (1 << 30) | (WORDS << 19) | 0x6480
        self.write(DMA, cfg)
        self.write(DMA + 0x28, 1)
        self.write(DMA, cfg | (1 << 31))
        self.write(DMA, cfg | (1 << 31) | (1 << 29))
        self.assertEqual(self.read(DMA + 0x1c) & 1, 1)
        for index in (0, WORDS - 1):
            self.assertEqual(self.read(RAM + 4 * index),
                             self.read(APB + 4 * index))
        self.assertEqual(self.read(RAM + 4 * WORDS), 0xdeadbeef)

    def test_unmodelled_bank_uses_bus_values(self):
        # Restoring a value must not create a register where the bus has none.
        self.write(0x600c001c, self.read(0x600c001c) | 1)
        self.write(DMA + 8, RAM)

        def copy(apb, count, save):
            self.write(DMA + 4, apb)
            self.write(DMA + 0x28, 1)
            self.write(DMA, (5 << 29) | (save << 30) | (count << 19))
            self.assertEqual(self.read(DMA + 0x1c) & 1, 1)

        for offset in range(0, 4 * (WORDS + 1), 4):
            self.write(RAM + offset, 0xaced0000 | offset)
        copy(APB, WORDS, False)
        self.assertEqual(self.read(APB), 0)
        self.assertEqual(self.read(APB + 4 * (WORDS - 1)), 0)
        copy(APB, WORDS, True)
        self.assertEqual(self.command(f'read {RAM:#x} {4 * WORDS}'),
                         ['0x' + '00' * (4 * WORDS)])
        self.assertEqual(self.read(RAM + 4 * WORDS), 0xaced0000 | (4 * WORDS))

        self.write(RAM, 0x12345678)
        copy(0x60034ffc, 2, True)
        self.assertEqual(self.read(RAM), 0x12345678)
        copy(0x60034ffc, 1, True)
        self.assertEqual(self.read(RAM), 0)
