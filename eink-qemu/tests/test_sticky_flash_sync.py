"""D-cache invalidation must expose a flash write without an MMU rewrite."""
from importlib import import_module

flash = import_module('eink-qemu.tests.test_esp32s3_flash')


class StickySync(flash.boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20
    transaction = flash.LargeFlash.transaction
    check_image = flash.LargeFlash.check_image

    def test_remap_refreshes_both_aliases_before_image_flush(self):
        spi = flash.SPI
        self.write(flash.MMU, flash.HIGH >> 16)
        self.write(flash.MMU + 4, flash.HIGH >> 16)
        self.write(flash.MMU, 1 << 14)
        self.write(spi + 4, flash.HIGH)
        self.write(spi + 0x1c, 31 << 26)
        self.write(spi + 0x24, 31)
        self.write(spi, 1 << 30)
        self.write(spi + 0x58, 0x12345678)
        self.transaction(0x12, 0x48000000)
        self.assertEqual(self.read(0x3c010000), 0xffffffff)
        self.write(flash.MMU, flash.HIGH >> 16)
        for addr in (0x3c000000, 0x3c010000):
            self.assertEqual(self.read(addr), 0x12345678)
        self.write(spi, 1 << 30)
        self.transaction(0x21, 0x40000000)
        self.write(0x600c402c, 0x3c010000)
        self.write(0x600c4030, 1)
        self.write(0x600c4028, 1)
        for addr in (0x3c000000, 0x3c010000):
            self.assertEqual(self.read(addr), 0xffffffff)

    def test_mapped_flash_after_program(self):
        spi = flash.SPI
        self.write(flash.MMU, flash.HIGH >> 16)
        self.assertEqual(self.read(0x3c000000), 0xffffffff)
        self.write(spi + 4, flash.HIGH)
        self.write(spi + 0x1c, 31 << 26)
        self.write(spi + 0x24, 31)
        self.write(spi, 1 << 30)
        self.write(spi + 0x58, 0xdead1234)
        self.transaction(0x12, 0x48000000)
        self.check_image(0xdead1234)
        self.command('clock_step 10000000')
        self.write(flash.MMU + 4, 1 << 15)
        self.write(0x600c402c, 0x3c010000)
        self.write(0x600c4030, 1)
        self.write(0x600c4028, 1)
        self.assertEqual(self.read(0x3c000000), 0xffffffff)
        self.write(0x600c402c, 0x3c000000)
        self.write(0x600c4030, 1)
        self.write(0x600c4028, 1)
        self.assertEqual(self.read(0x600c4028) & 9, 8)
        self.assertEqual(self.read(0x3c000000), 0xdead1234)
        self.write(spi, 1 << 30)
        self.transaction(0x21, 0x40000000)
        self.check_image(0xffffffff)
        self.write(0x600c402c, 0)
        self.write(0x600c4030, 0)
        self.write(0x600c4028, 1)
        self.assertEqual(self.read(0x3c000000), 0xffffffff)
