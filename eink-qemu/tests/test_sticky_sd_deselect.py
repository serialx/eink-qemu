"""An incomplete SD command ends when the host releases CS."""
from importlib import import_module

sticky = import_module('eink-qemu.tests.test_sticky')

GPIO = 0x60004000
SPI = 0x60024000


class CardFraming(sticky.StickyCard):
    def exchange(self, data):
        self.write(SPI + 0x10, 0x18000001)
        self.write(SPI + 0x1c, len(data) * 8 - 1)
        for offset in range(0, len(data), 4):
            self.write(SPI + 0x98 + offset,
                       int.from_bytes(data[offset:offset + 4], 'little'))
        self.write(SPI, 1 << 24)
        self.command('clock_step 100000')
        return self.read(SPI + 0x9c) >> 24

    def test_partial_command_then_cmd0(self):
        for pin in (8, 12, 13, 14):
            self.write(0x60009004 + pin * 4, 0x1300)
        cmd0 = bytes.fromhex('40 00 00 00 00 95 ff ff')
        self.assertEqual(self.exchange(cmd0), 1)
        self.exchange(b'\x45\x00')
        self.write(GPIO + 8, 1 << 8)
        self.exchange(b'\xff')
        self.write(GPIO + 12, 1 << 8)
        self.assertEqual(self.exchange(cmd0), 1)
