"""Invalidating one page table entry must preserve other mappings."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class X4ProAlias(boot.StockBootHarness):
    machine = 'x4pro'

    def test_remap_and_replace_alias_with_psram(self):
        mmu = 0x600c5000
        self.write(mmu, 1)
        self.write(mmu + 4, 1)
        self.write(mmu + 4, 1 << 14)
        self.assertEqual(self.read(0x3c000000), 0x78563412)
        self.write(mmu, 1 << 14)
        self.write(mmu + 4, 1)
        self.assertEqual(self.read(0x3c010000), 0x78563412)
        self.write(mmu, 1)
        self.write(mmu + 4, (1 << 15) | 1)
        self.write(0x3c010000, 0x87654321)
        self.assertEqual(self.read(0x3c010000), 0x87654321)
        self.assertEqual(self.read(0x3c000000), 0x78563412)
        self.write(mmu + 4, 1)
        self.assertEqual(self.read(0x3c010000), 0x78563412)


class StickyAlias(X4ProAlias):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_upper_flash_alias(self):
        mmu = 0x600c5000
        self.write(mmu, 0x101)
        self.write(mmu + 4, 0x101)
        self.assertEqual(self.read(0x3c010000), 0xffffffff)
        self.write(mmu, 1 << 14)
        self.assertEqual(self.read(mmu + 4), 0x101)
        self.assertEqual(self.read(0x3c010000), 0xffffffff)
