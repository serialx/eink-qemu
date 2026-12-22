"""W25Q256JV 8.2.35 and 8.2.36 power-down and release."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class StickyFlashSleep(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_write_enable_ignored_in_power_down(self):
        spi = 0x60002000

        def opcode(cmd):
            self.write(spi + 0x18, 1 << 31)
            self.write(spi + 0x20, (7 << 28) | cmd)
            self.write(spi, 1 << 18)
            self.command('clock_step 100000')

        opcode(0xb9)
        opcode(0x06)
        opcode(0xab)
        self.write(spi, 1 << 27)  # RDSR
        self.assertEqual(self.read(spi + 0x2c) & 2, 0)
