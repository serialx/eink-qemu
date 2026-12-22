"""Exercise the ESP32-S3 SPI1 and cache windows with a W25Q256."""
from importlib import import_module
from pathlib import Path
import time

boot = import_module('eink-qemu.tests.test_x4pro_boot')
SPI = 0x60002000
MMU = 0x600C5000
HIGH = 0x1010000


class LargeFlash(boot.StockBootHarness):
    flash_size = 32 << 20

    def transaction(self, opcode, phases=0):
        self.write(SPI + 0x18, 0x80000000 | phases)
        self.write(SPI + 0x20, (7 << 28) | opcode)
        self.write(SPI, 1 << 18)
        return self.read(SPI + 0x58)

    def check_image(self, expected):
        # m25p80 flushes a dirty page asynchronously on deselect.
        with (Path(self.directory.name) / 'flash.bin').open('rb', buffering=0) as f:
            for _ in range(100):
                f.seek(HIGH)
                data = int.from_bytes(f.read(4), 'little')
                if data == expected:
                    break
                time.sleep(.01)
            self.assertEqual(data, expected)
            f.seek(HIGH & 0xffffff)
            self.assertEqual(f.read(4), bytes.fromhex('12345678'))

    def test_four_byte_flash(self):
        self.write(SPI + 4, HIGH)
        self.write(SPI + 0x1c, 31 << 26)
        self.write(SPI + 0x24, 31)
        self.write(SPI + 0x28, 31)
        self.write(SPI, 1 << 28)
        self.assertEqual(self.read(SPI + 0x58) & 0xffffff, 0x1940ef)
        for mode in [False, True]:
            if mode:
                self.transaction(0xb7)  # EN4B
            self.write(SPI, 1 << 30)  # WREN
            self.write(SPI + 0x58, 0xdead1234)
            if mode:
                self.write(SPI, 1 << 25)
            else:
                self.transaction(0x12, 0x48000000)
            self.check_image(0xdead1234)
            self.write(MMU, 1 << 14)
            self.write(SPI + 0x58, 0)
            self.assertEqual(self.transaction(3 if mode else 0x13, 0x50000000),
                             0xdead1234)
            self.write(MMU, HIGH >> 16)
            self.assertEqual(self.read(0x3c000000), 0xdead1234)
            self.write(MMU, 1 << 14)
            self.write(SPI, 1 << 30)
            self.write(SPI + 4, HIGH + 17)
            self.transaction(0x20 if mode else 0x21, 0x40000000)
            self.write(SPI + 4, HIGH)
            self.assertEqual(self.transaction(5, 0x10000000) & 3, 0)
            self.check_image(0xffffffff)
            self.write(MMU, HIGH >> 16)
            self.assertEqual(self.read(0x3c000000), 0xffffffff)
