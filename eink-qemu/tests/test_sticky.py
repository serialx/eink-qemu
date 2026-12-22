"""Sticky power latches, charger, ADC, card detect and button wiring."""
from importlib import import_module
from pathlib import Path
import tempfile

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

    def test_remove_supply_after_shutdown(self):
        self.qmp('qom-set', path='/machine', property='external-power',
                 value=True)
        self.write(GPIO + 0x2c, HOLD | LOCK)
        self.command('clock_step 2000000')
        self.assertTrue(self.powered())
        self.qmp('qom-set', path='/machine', property='external-power',
                 value=False)
        self.command('clock_step 2000000')
        self.assertFalse(self.powered())


class StickyCard(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        card = Path(temp.name) / 'sd.bin'
        with card.open('wb') as f:
            f.truncate(32 << 20)
        self.extra_qemu_args = ['-drive', f'file={card},if=sd,format=raw']
        super().setUp()
        self.write(GPIO + 0x554 + 13 * 4, 101)
        self.write(GPIO + 0x554 + 14 * 4, 103)
        self.write(GPIO + 0x154 + 102 * 4, 0x80 | 12)
        self.write(GPIO + 4, 1 << 10)
        self.write(GPIO + 0x20, (1 << 10) | (1 << 8))

    def send(self, cmd, arg=0):
        spi = 0x60024000
        payload = bytes([0x40 | cmd]) + arg.to_bytes(4, 'big') + b'\xff' * 3
        self.write(spi + 0x10, 0x18000001)
        self.write(spi + 0x1c, 63)
        self.write(spi + 0x98, int.from_bytes(payload[:4], 'little'))
        self.write(spi + 0x9c, int.from_bytes(payload[4:], 'little'))
        self.write(spi, 1 << 24)
        self.command('clock_step 1000000')
        return self.read(spi + 0x9c) >> 24

    def test_spi_probe(self):
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 11))
        self.assertEqual(self.send(0), 1)
        self.assertEqual(self.send(5), 5)  # SDIO unsupported, still idle
        self.assertEqual(self.send(59, 1), 1)
        self.write(GPIO + 0x0c, 1 << 10)
        self.assertEqual(self.send(0), 0xff)


class StickyPowerOn(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_power_hold(self):
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 4))
        self.command('clock_step 2999000000')
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 4))
        self.command('clock_step 1000000')
        self.assertTrue(self.read(GPIO + 0x3c) & (1 << 4))

    def test_defer_new_direction_keys_until_power_release(self):
        def press(key, value):
            self.qmp('qom-set', path='/machine/sticky-keys', property=key,
                     value=value)

        def buttons():
            return (~self.read(GPIO + 0x3c) >> 4) & 7

        power, up, down = 1, 2, 4
        self.write(GPIO + 0x14, HOLD)
        self.write(GPIO + 0x30, HOLD)
        self.command('clock_step 2400000000')
        press('up', True)
        press('down', True)
        self.assertEqual(buttons(), power)
        press('up', False)
        self.command('clock_step 599999999')
        self.assertEqual(buttons(), power)
        self.command('clock_step 1')
        self.assertEqual(buttons(), down)

        # A key already held at power-on is a real boot chord. Autorepeat
        # keeps it visible, but a release followed by a new press does not.
        self.command('set_irq_in /machine/sticky-keys boot 0 1')
        press('down', True)
        self.assertEqual(buttons(), power | down)
        press('down', False)
        press('down', True)
        press('up', True)
        self.assertEqual(buttons(), power)
        self.command('clock_step 3000000000')
        self.assertEqual(buttons(), up | down)
        press('up', False)
        press('down', False)
        self.assertEqual(buttons(), 0)
