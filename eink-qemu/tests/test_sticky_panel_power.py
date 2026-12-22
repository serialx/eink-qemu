"""Sticky panel power and BUSY through the board's GPIO47 switch."""
from importlib import import_module
import unittest

panels = import_module('eink-qemu.tests.test_panel_counters')
GPIO = 0x60004000
SUPPLY = 1 << (47 - 32)
HOLD = 1 << (45 - 32)
LOCK = 1 << (46 - 32)


@unittest.skipUnless(panels.XTENSA.exists(), 'build qemu-system-xtensa first')
class StickyPanelPower(unittest.TestCase):
    def start_refresh(self, panel):
        q = panels.Qtest(self, panels.XTENSA, f'sticky,panel={panel}',
                         ['-global', 'x4pro-keys.power-boot-ms=0'])
        q.write(GPIO + 0x10, HOLD | SUPPLY)
        q.write(GPIO + 0x2c, HOLD | LOCK | SUPPLY)
        q.write(GPIO + 0x20, 1 << 15)  # CS low
        q.pin('rst', 0)
        q.pin('rst', 1)
        q.command('clock_step 10000000')
        if panel == 'ssd2677':
            q.uc_command(0x04)
            q.command('clock_step 20000000')
            q.uc_command(0x12)
        else:
            q.uc_command(0x20)
        self.assertTrue(q.prop('busy'))
        self.assertEqual(q.counters(), (0, 0))
        return q

    def test_supply_loss_cancels_refresh(self):
        for panel in ('ssd1677', 'ssd2677'):
            for cut in (SUPPLY, HOLD):
                with self.subTest(panel=panel, cut=cut):
                    q = self.start_refresh(panel)
                    q.write(GPIO + 0x18, cut)
                    q.command('clock_step 2000000')
                    self.assertEqual(q.qmp('qom-get', path='/machine',
                                           property='powered'), cut == SUPPLY)
                    # GPIO18 is active high on SSD1677, low on SSD2677.
                    levels = int(q.command(f'readl {GPIO + 0x3c:#x}')[0], 0)
                    self.assertEqual(bool(levels & (1 << 18)), panel == 'ssd2677')
                    busy = q.prop('busy')
                    q.command('clock_step 2000000000')
                    self.assertEqual((busy, q.counters()), (False, (0, 0)))

    def test_glass_ignores_repeated_activation_while_busy(self):
        q = self.start_refresh('ssd1677')
        q.command('clock_step 150000000')
        q.uc_command(0x20)
        q.command('clock_step 150000000')
        self.assertEqual(q.counters(), (1, 300000000))
        self.assertFalse(q.prop('busy'))

    def test_held_supply_across_deep_sleep(self):
        for panel in ('ssd1677', 'ssd2677'):
            with self.subTest(panel=panel):
                q = self.start_refresh(panel)
                q.write(0x600080dc, 7 << 24)  # hold GPIO45, 46, 47
                q.write(GPIO + 0x18, HOLD | SUPPLY)
                q.write(0x60008090, 1 << 31)
                q.write(0x60008004, 13600)
                q.write(0x60008008, 1 << 16)
                q.write(0x6000803c, 8 << 15)
                q.write(0x60008018, 1 << 31)
                q.command('clock_step 110000000')
                q.qmp('query-status')
                reason = int(q.command('readl 0x60008038')[0], 0)
                self.assertEqual(reason & 63, 5)  # deep-sleep wakeup
                self.assertTrue(q.prop('busy'))
                q.command('clock_step 2000000000')
                self.assertEqual(q.prop('refreshes'), 1)
