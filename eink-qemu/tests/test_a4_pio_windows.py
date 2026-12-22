"""ESP32-S3 TRM 30.5.5.1 PIO high-part buffer selection."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class A4Pio(boot.StockBootHarness):
    machine = 'eego_a4'

    def test_rx_high_part(self):
        spi = 0x60024000
        self.write(spi + 0x98, 0x12345678)
        self.write(spi + 0xb8, 0)
        self.write(spi + 0x10, (1 << 28) | (1 << 24))
        self.write(spi + 0x1c, 31)
        self.write(spi, 1 << 24)
        self.command('clock_step 100000')
        self.assertFalse(self.read(spi) & (1 << 24))
        self.assertEqual(self.read(spi + 0x98), 0x12345678)
        self.assertEqual(self.read(spi + 0xb8), 0xffffffff)

    def test_tx_high_part(self):
        spi = 0x60024000
        for pin, signal in ((42, 101), (45, 103), (21, 110)):
            self.write(0x60004554 + 4 * pin, signal)
        self.write(0x60004024, 1 << 14)
        self.write(spi + 0x98, 0)
        self.write(spi + 0xb8, 4)
        self.write(spi + 0x10, (1 << 27) | (1 << 25))
        self.write(spi + 0x1c, 7)
        self.write(spi, 1 << 24)
        self.command('clock_step 100000')
        self.assertTrue(self.qmp('qom-get', path='/machine/peripheral/panel',
                                 property='busy'))
