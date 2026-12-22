"""A chip-select break within a byte discards the incomplete command."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
GPIO = 0x60004000
SPI = 0x60024000
CS = 1 << 21


class A4Select(boot.StockBootHarness):
    machine = 'eego_a4'

    def test_gpio_select_pulse_during_byte(self):
        for pin, signal in ((42, 101), (45, 103), (21, 256)):
            self.write(0x60009004 + 4 * pin, 0x1200)
            self.write(GPIO + 0x554 + 4 * pin, signal)
        self.write(GPIO + 0x24, CS | (1 << 14))
        self.write(SPI + 0x0c, (15 << 18) | (63 << 12) | (31 << 6) | 63)
        self.write(SPI + 0x10, 1 << 27)
        self.write(SPI + 0x1c, 7)
        self.write(SPI + 0x98, 0x04)  # Power on
        self.write(SPI, 1 << 24)
        self.command('clock_step 35000')
        self.write(GPIO + 8, CS)
        self.assertTrue(self.read(GPIO + 0x3c) & CS)
        self.command('clock_step 40000')
        self.write(GPIO + 12, CS)
        self.command('clock_step 100000')
        self.assertFalse(self.read(SPI) & (1 << 24))
        self.assertFalse(self.qmp('qom-get', path='/machine/peripheral/panel',
                                  property='busy'))
