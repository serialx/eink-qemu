"""Observe the SPI card's R1 status across commands and SDIO probes."""
from importlib import import_module

card = import_module('eink-qemu.tests.test_sticky')


class StickyCommandStatus(card.StickyCard):
    def send_crc(self, cmd, arg, crc):
        spi = 0x60024000
        payload = bytes([0x40 | cmd]) + arg.to_bytes(4, 'big') + bytes([crc, 255, 255])
        self.write(spi + 0x10, 0x18000001)
        self.write(spi + 0x1c, 63)
        self.write(spi + 0x98, int.from_bytes(payload[:4], 'little'))
        self.write(spi + 0x9c, int.from_bytes(payload[4:], 'little'))
        self.write(spi, 1 << 24)
        self.command('clock_step 1000000')
        return self.read(spi + 0x9c) >> 24

    def test_crc_command_before_and_after_sdio_probe(self):
        sequence = [(0, 0, 0x95), (59, 1, 0x83), (5, 0, 0x5b), (59, 1, 0x83)]
        self.assertEqual([self.send_crc(*c) for c in sequence], [1, 1, 5, 1])

    def test_bad_command_crc_is_reported_once(self):
        sequence = [(0, 0, 0x95), (59, 1, 0x83), (59, 1, 0x81), (59, 1, 0x83)]
        self.assertEqual([self.send_crc(*c) for c in sequence], [1, 1, 9, 1])

    def test_corrupt_command_cannot_disable_crc(self):
        sequence = [(0, 0, 0x95), (59, 1, 0x83), (59, 0, 0x93),
                    (58, 0, 0xff), (59, 0, 0x91), (59, 0, 0x93)]
        self.assertEqual([self.send_crc(*c) for c in sequence],
                         [1, 1, 9, 9, 1, 1])
