"""Only a loss of controller power interrupts the A4's VCOM measurement."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
GPIO = 0x60004000
SPI = 0x60024000


class A4Rail(boot.StockBootHarness):
    machine = 'eego_a4'
    extra_qemu_args = ['-global', 'x4pro-keys.power-boot-ms=0']

    def busy(self):
        return self.qmp('qom-get', path='/machine/peripheral/panel',
                        property='busy')

    def start_measurement(self):
        def send(value):
            self.write(SPI + 0x98, value)
            self.write(SPI, 1 << 24)
            self.command('clock_step 100000')

        for pin, signal in ((42, 101), (45, 103), (21, 110)):
            self.write(0x60009004 + 4 * pin, 0x1200)
            self.write(GPIO + 0x554 + 4 * pin, signal)
        self.write(GPIO + 8, 1 << 4)
        self.write(GPIO + 0x24, (1 << 4) | (1 << 14))
        self.write(SPI + 0x10, 1 << 27)
        self.write(SPI + 0x1c, 7)
        send(0x04)
        self.command('clock_step 50000000')
        self.assertFalse(self.busy())
        send(0x80)
        self.write(GPIO + 8, 1 << 14)
        send(1)
        self.assertTrue(self.busy())

    def test_latch_cut_during_measurement(self):
        self.start_measurement()
        self.write(GPIO + 12, 1 << 4)
        self.assertFalse(self.busy())
        self.command('clock_step 1000000000')
        self.qmp('qom-set', path='/machine/eego_a4-keys', property='power',
                 value=True)
        self.qmp('query-status')
        self.assertEqual(self.read(GPIO + 0x20), 0)
        self.assertFalse(self.busy())
        self.start_measurement()

    def test_deep_sleep_keeps_panel_power(self):
        self.start_measurement()
        rtc = 0x60008000
        self.write(0x600084dc, 8 << 27)  # EXT0 on Power, active high
        self.write(rtc + 0x64, 1 << 30)
        self.write(rtc + 0x90, 1 << 31)
        self.write(rtc + 0x3c, 1 << 15)
        self.write(rtc + 0x18, 1 << 31)
        self.assertEqual(self.qmp('query-status')['status'], 'suspended')
        self.qmp('qom-set', path='/machine/eego_a4-keys', property='power',
                 value=True)
        self.assertEqual(self.qmp('query-status')['status'], 'running')
        self.assertEqual(self.read(rtc + 0x38) & 63, 5)  # deep-sleep reset
        self.command('clock_step 4600000000')
        self.assertTrue(self.busy())
        self.command('clock_step 100000000')
        self.assertFalse(self.busy())
