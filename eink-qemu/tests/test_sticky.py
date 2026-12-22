"""Sticky power latches, charger, ADC, card detect and button wiring."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
GPIO = 0x60004000
ADC1 = 0x6000880C
HOLD = 1 << 13
LOCK = 1 << 14


class Sticky(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20
    extra_qemu_args = ['-global', 'x4pro-keys.power-boot-ms=0']

    def powered(self):
        return self.qmp('qom-get', path='/machine', property='powered')

    def test_latches(self):
        self.write(GPIO + 0x10, HOLD | LOCK)
        self.write(GPIO + 0x2c, HOLD | LOCK)
        self.write(GPIO + 0x18, HOLD)
        self.assertTrue(self.powered())
        self.write(GPIO + 0x18, LOCK)
        self.command('clock_step 2000000')
        self.assertFalse(self.powered())
        self.qmp('system_reset')
        self.assertFalse(self.powered())
        self.qmp('qom-set', path='/machine/sticky-keys', property='power',
                 value=True)
        self.assertTrue(self.powered())
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 4))

    def test_charger_and_detect(self):
        self.assertTrue(self.read(GPIO + 0x3c) & (1 << 11))
        self.write(GPIO + 0x2c, 1 << 7)
        self.assertTrue(self.read(GPIO + 0x40) & (1 << 8))
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 9))
        self.write(ADC1, 1 << (19 + 8))
        self.assertEqual(self.read(ADC1) & 0xffff, 0)
        self.write(ADC1, 1 << (19 + 9))
        self.assertEqual(self.read(ADC1) & 0xffff, 2048)
        self.qmp('qom-set', path='/machine', property='external-power',
                 value=True)
        self.assertFalse(self.read(GPIO + 0x40) & (1 << 8))
        self.assertTrue(self.read(GPIO + 0x3c) & (1 << 9))
        self.write(ADC1, 1 << (19 + 8))
        self.assertEqual(self.read(ADC1) & 0xffff, 4095)
        self.write(GPIO + 0x14, 1 << 7)
        self.assertTrue(self.read(GPIO + 0x40) & (1 << 8))
