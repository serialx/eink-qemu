# SPDX-License-Identifier: GPL-2.0-or-later
"""S3 data-bus SRAM starts at 0x3fc88000 (TRM section 4.3)."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
DMA = 0x6001a000
BLE = 0x60031000
MAC = 0x60033000
SRAM = 0x3fc88000


class StickyDmaBounds(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_backup_must_not_use_reserved_bytes_below_sram(self):
        self.write(DMA + 4, MAC)
        self.write(MAC, 0x12345678)
        for addr in (SRAM - 4, SRAM):
            with self.subTest(addr=hex(addr)):
                self.write(addr, 0)
                self.write(DMA + 8, addr)
                self.write(DMA, (7 << 29) | (1 << 19))
                self.assertEqual(self.read(addr), 0 if addr < SRAM else 0x12345678)

    def test_ble_must_not_map_reserved_bytes_below_sram(self):
        self.write(BLE + 0x2c4, 1)
        for addr in (SRAM - 16, SRAM):
            with self.subTest(addr=hex(addr)):
                self.write(BLE + 0x204, (addr - 0x3fc00000) >> 2)
                self.write(addr, 0x2802)
                self.write(addr + 4, 624 << 16)
                self.write(addr + 8, (1000 << 16) | 0x200)
                self.write(BLE + 0x18, 32)
                self.write(BLE + 0x100, 1 << 31)
                self.command('clock_step 3000000')
                self.assertEqual(self.read(BLE + 0x14) & 32, 0 if addr < SRAM else 32)
