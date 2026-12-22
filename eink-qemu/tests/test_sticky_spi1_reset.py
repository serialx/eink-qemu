"""An ESP32-S3 power-on reset restores the SPI1 phase enables."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class StickySPI1(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_spi1_reset(self):
        spi = 0x60002000
        self.write(spi + 4, 0x1010000)
        self.write(spi + 8, 0xffffffff)
        self.write(spi + 0x18, 0xd0000000)
        self.write(spi + 0x1c, 31 << 26)
        self.write(spi + 0x20, (7 << 28) | 0x13)
        self.write(spi + 0x24, 255)
        self.write(spi + 0x28, 31)
        self.write(spi + 0x2c, 0xff)
        self.write(spi + 0x34, 1)
        self.qmp('system_reset')
        self.qmp('query-status')
        for offset, mask, expected in (
                (4, 0xffffffff, 0), (8, 0xffffffff, 0x2ca000),
                (0x18, 0xf8000000, 0x80000000),
                (0x1c, 63 << 26, 23 << 26), (0x20, 0xffff, 0),
                (0x24, 0x3ff, 0), (0x28, 0x3ff, 0),
                (0x2c, 0xffffff, 0), (0x34, 3, 2)):
            with self.subTest(offset=hex(offset)):
                self.assertEqual(self.read(spi + offset) & mask, expected)
