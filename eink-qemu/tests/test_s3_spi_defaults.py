"""ESP32-S3 TRM registers 30.3–5, 30.8–9 and 30.13."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class ReaderSpiDefaults(boot.StockBootHarness):
    machine = 'eego_a4'

    def test_reset(self):
        for spi in (0x60024000, 0x60025000):
            for offset, mask, expected in (
                    (0x0c, 0x803fffff, 0x80003043),
                    (0x10, 1 << 31, 1 << 31),
                    (0x14, 0xffffffff, 0xb8410007),
                    (0x18, 0xffffffff, 0x78000000),
                    (0x20, 0xffffffff, 0x3e if spi == 0x60024000 else 6)):
                with self.subTest(spi=hex(spi), offset=hex(offset)):
                    self.assertEqual(self.read(spi + offset) & mask, expected)
