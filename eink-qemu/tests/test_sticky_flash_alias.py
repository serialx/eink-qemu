"""Invalidating one page table entry must preserve other mappings."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class StickyAlias(boot.StockBootHarness):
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
