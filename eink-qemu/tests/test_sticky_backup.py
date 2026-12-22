# SPDX-License-Identifier: GPL-2.0-or-later
"""The S3 ROM saves APB registers before putting the MAC to sleep."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
DMA = 0x6001a000
MAC = 0x60033000
RAM = 0x3fc90000


class StickyBackup(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def copy(self, save, ram=RAM, apb=MAC):
        control = (1 << 31) | (save << 30) | (2 << 19)
        self.write(DMA + 4, apb)
        self.write(DMA + 8, ram)
        self.write(DMA + 0x28, 1)
        self.write(DMA, control)
        self.write(DMA, control | (1 << 29))
        self.assertEqual(self.read(DMA + 0x1c), 1)
        self.write(DMA + 0x28, 1)
        self.assertEqual(self.read(DMA + 0x1c), 0)

    def test_round_trip(self):
        self.write(MAC, 0x76543210)
        self.write(MAC + 4, 0x54321076)
        self.write(RAM + 8, 0xbeef)
        self.copy(True)
        self.assertEqual(self.read(RAM), 0x76543210)
        self.assertEqual(self.read(RAM + 4), 0x54321076)
        self.assertEqual(self.read(RAM + 8), 0xbeef)
        self.write(MAC, 0)
        self.copy(False)
        self.assertEqual(self.read(MAC), 0x76543210)

    def test_invalid_windows(self):
        self.write(RAM, 0x1234)
        self.write(MAC, 0x5678)
        self.copy(True, apb=DMA)
        self.copy(True, apb=MAC + 0x1ffc)
        self.copy(False, ram=DMA)
        self.copy(False, ram=0xffffffff)
        self.assertEqual(self.read(RAM), 0x1234)
        self.assertEqual(self.read(MAC), 0x5678)


class X4ProBackup(StickyBackup):
    machine = 'x4pro'
    flash_size = 16 << 20


class PiccoBackup(X4ProBackup):
    machine = 'picco'
