"""SPI_CK_DIS suppresses the pad clock on an otherwise selected device."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class A4Clock(boot.StockBootHarness):
    machine = 'eego_a4'

    def test_clock_disabled(self):
        spi = 0x60024000
        for pin, signal in ((42, 101), (45, 103), (21, 110)):
            self.write(0x60009004 + 4 * pin, 0x1200)
            self.write(0x60004554 + 4 * pin, signal)
        self.write(0x60004024, 1 << 14)
        self.write(spi + 0x10, 1 << 27)
        self.write(spi + 0x1c, 7)
        self.write(spi + 0x98, 0x04)
        for disabled in (True, False):
            self.write(spi + 0x20, 0x3e | (disabled << 6))
            self.write(spi, 1 << 24)
            self.command('clock_step 100000')
            self.assertEqual(self.qmp('qom-get', path='/machine/peripheral/panel',
                                      property='busy'), not disabled)
