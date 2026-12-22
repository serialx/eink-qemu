# SPDX-License-Identifier: GPL-2.0-or-later
"""Offline S3 controller tests with exchange entries in internal DRAM."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
BLE = 0x60031000
LP = 0x60042000
RTC = 0x60008000
TABLE = 0x3fc90000
END = 1 << 5


class StickyBleEvents(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def program(self, index, coarse, duration):
        addr = TABLE + 16 * index
        self.write(BLE + 0x204, (TABLE - 0x3fc00000) >> 2)
        self.write(BLE + 0x2c4, 1)
        self.write(addr, (coarse << 16) | 0x2802)
        self.write(addr + 4, 624 << 16)
        self.write(addr + 8, (duration << 16) | 0x200)
        self.write(BLE + 0x100, (1 << 31) | index)

    def test_event_duration_encodings(self):
        # ROM r_sch_prog_push stores either us or half-slots with bit 15 set.
        for duration, ns in ((2000, 2000000), (0x8040, 64 * 312500)):
            with self.subTest(duration=duration):
                self.write(BLE + 0x1c, 1 << 31)
                coarse = self.read(BLE + 0x1c) + 4
                until_start = 3 * 312500 + (1 + self.read(BLE + 0x20)) * 500
                self.write(BLE + 0x18, END)
                self.program(0, coarse, duration)
                self.command(f'clock_step {until_start + ns - 1}')
                self.assertEqual(self.read(BLE + 0x14) & END, 0)
                self.command('clock_step 1')
                self.assertEqual(self.read(BLE + 0x14) & END, END)

    def test_nonoverlapping_events_queued_before_first_completion(self):
        self.write(BLE + 0x0c, END)
        self.program(0, 4, 1000)
        self.program(1, 20, 1000)
        self.command('clock_step 3000000')
        self.assertEqual(self.read(BLE + 0x10), END)
        self.assertEqual(self.read(TABLE) & 0x38, 0x18)
        self.assertEqual(self.read(TABLE + 16) & 0x38, 0)
        self.write(BLE + 0x18, END)
        self.command('clock_step 6000000')
        self.assertEqual(self.read(TABLE + 16) & 0x38, 0x18)
        self.assertEqual(self.read(BLE + 0x10), END)

    def test_controller_reset_cancels_pending_completion(self):
        self.write(BLE + 0x0c, END)
        self.program(0, 4, 1000)
        self.write(BLE, 1 << 31)
        self.assertFalse(self.read(BLE) & (1 << 31))
        self.command('clock_step 4000000')
        self.assertEqual(self.read(TABLE) & 0x38, 0)
        self.assertEqual(self.read(BLE + 0x14), 0)

    def test_deep_sleep_stops_exchange_before_timer_wake(self):
        self.write(BLE + 0x0c, END)
        self.program(0, 4, 1000)
        self.write(RTC + 0x90, 1 << 31)
        self.write(RTC + 4, 13600)
        self.write(RTC + 8, 1 << 16)
        self.write(RTC + 0x3c, 8 << 15)
        self.write(RTC + 0x18, 1 << 31)
        self.command('clock_step 4000000')
        self.assertTrue(self.qmp('qom-get', path='/machine/soc/rtc_cntl',
                                 property='deep-sleep'))
        self.assertEqual(self.read(TABLE) & 0x38, 0)
        self.assertEqual(self.read(BLE + 0x14), 0)
        self.command('clock_step 100000000')
        self.qmp('query-status')
        self.assertEqual(self.read(RTC + 0x38) & 63, 5)
        self.assertEqual(self.read(BLE + 0x14), 0)

    def test_rail_loss_stops_exchange(self):
        gpio = 0x60004000
        self.write(BLE + 0x0c, END)
        self.command('clock_step 3100000000')
        self.write(BLE + 0x1c, 1 << 31)
        self.program(0, self.read(BLE + 0x1c) + 20, 1000)
        self.write(gpio + 0x2c, 3 << 13)
        self.command('clock_step 10000000')
        self.assertFalse(self.qmp('qom-get', path='/machine',
                                  property='powered'))
        self.assertEqual(self.read(TABLE) & 0x38, 0)
        self.assertEqual(self.read(BLE + 0x14), 0)

    def test_soft_reset_preserves_interrupt_configuration(self):
        # ROM r_rwip_sleep saves the mask immediately after a radio reset.
        self.write(BLE + 0x0c, 0x640166)
        self.write(BLE + 0x2d8, 0x1e)
        self.write(BLE, 0x8010070f)
        self.assertEqual(self.read(BLE + 0x0c), 0x640166)
        self.assertEqual(self.read(BLE + 0x2d8), 0x1e)
        self.program(0, 4, 1000)
        self.command('clock_step 3000000')
        self.assertEqual(self.read(BLE + 0x10), END)
        self.qmp('system_reset')
        self.assertEqual(self.read(BLE + 0x0c), 0)
        self.assertEqual(self.read(BLE + 0x2d8), 0)
