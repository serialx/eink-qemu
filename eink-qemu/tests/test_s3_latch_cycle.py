"""Power is physically removed between boots on a latch-controlled board."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
GPIO = 0x60004000
RTC = 0x60008000


class LatchCycle(boot.StockBootHarness):
    machine = 'eego_a4,gauge=adc'
    extra_qemu_args = ['-global', 'x4pro-keys.power-boot-ms=0']

    def test_latch_cold_boot_clears_rtc_store(self):
        self.write(GPIO + 8, 1 << 4)
        self.write(GPIO + 0x24, 1 << 4)
        retained = (RTC + 0x50, RTC + 0x5c, 0x50000000, 0x600fe000)
        for addr in retained:
            self.write(addr, 0x12345678)
        self.write(GPIO + 0x0c, 1 << 4)
        self.command('clock_step 1000000000')
        self.qmp('qom-set', path='/machine/eego_a4-keys', property='power',
                 value=True)
        self.qmp('query-status')
        self.assertEqual(self.read(RTC + 0x38) & 63, 1)
        self.assertEqual(self.read(GPIO + 0x20), 0)
        for addr in retained:
            self.assertEqual(self.read(addr), 0, hex(addr))
