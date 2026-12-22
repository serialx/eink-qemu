# SPDX-License-Identifier: GPL-2.0-or-later
"""ESP32-S3 Bluetooth controller sleep and interrupt handshake."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
BLE = 0x60031000
LP = 0x60042000
MASK = BLE + 0x0c
STATUS = BLE + 0x10
RAW = BLE + 0x14
ACK = BLE + 0x18
MATRIX = 0x600c218c


class StickyBle(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_software_wake_and_clock_restoration(self):
        self.write(MASK, 8)
        self.write(LP + 4, 1000000)
        self.write(LP, 0x80000047)
        self.assertTrue(self.read(LP) & (1 << 15))
        self.command('clock_step 100000')
        self.assertEqual(self.read(LP + 8), 100)
        self.write(LP, self.read(LP) | 16)
        self.command('clock_step 50000')
        self.assertEqual(self.read(STATUS), 8)
        self.assertTrue(self.read(MATRIX) & (1 << 8))
        self.write(MASK, 0)
        self.assertEqual(self.read(STATUS), 0)
        self.assertEqual(self.read(RAW), 8)
        self.write(ACK, 8)
        self.assertEqual(self.read(RAW), 0)
        self.write(LP, self.read(LP) | 8)
        self.write(ACK, 0xffffffff)
        self.write(MASK, 9)
        self.command('clock_step 625000')
        self.assertEqual(self.read(STATUS), 1)
        self.write(ACK, 1)
        self.assertFalse(self.read(MATRIX) & (1 << 8))
        self.command('clock_step 1000000000')
        self.assertEqual(self.read(STATUS), 0)

    def test_restore_slot_cleared_before_interrupt_enable(self):
        # r_rwip_wakeup requests clock correction, clears all pending
        # interrupts and only then unmasks SLOT. Another core can run
        # through a slot boundary between those MMIO operations.
        self.write(MASK, 8)
        self.command('clock_step 552563')
        self.write(LP, 0x4e)
        self.command('clock_step 72468')
        self.assertEqual(self.read(RAW), 1)
        self.assertEqual(self.read(STATUS), 0)
        self.write(ACK, 0xffffffff)
        self.command('clock_step 118')
        self.write(MASK, 9)
        self.write(MASK, 0x600009)
        self.command('clock_step 624850')
        self.assertEqual(self.read(STATUS), 0)
        self.command('clock_step 1')
        self.assertEqual(self.read(STATUS), 1)
        self.assertTrue(self.read(MATRIX) & (1 << 8))
        self.assertEqual(self.read(BLE + 0x2d8), (1 << 10) | (1 << 5))
        self.command('clock_step 6250000')
        self.write(BLE + 0x2d8, 1)
        self.write(ACK, 1)
        self.command('clock_step 6250000')
        self.assertEqual(self.read(RAW), 0)
        self.assertEqual(self.read(BLE + 0x2d8), 0)

    def test_latched_slot_delivered_once_on_unmask(self):
        self.write(LP, 8)
        self.command('clock_step 625000')
        self.assertEqual(self.read(RAW), 1)
        self.write(MASK, 1)
        self.assertEqual(self.read(STATUS), 1)
        self.write(ACK, 1)
        self.command('clock_step 1250000')
        self.assertEqual(self.read(RAW), 0)

    def test_timer_fifo_and_past_target(self):
        fifo = BLE + 0x2d8
        self.write(fifo, 0x8000001e)
        self.write(BLE + 0xec, 3)
        self.write(BLE + 0xf0, 620)
        self.write(MASK, 0x800)
        self.command('clock_step 939499')
        self.assertEqual(self.read(RAW), 0)
        self.command('clock_step 1')
        self.assertEqual(self.read(STATUS), 0x800)
        self.assertEqual(self.read(fifo), (0x800 << 10) | 0x3e)
        self.command('clock_step 2000000')
        self.write(fifo, self.read(fifo) | 1)
        self.assertEqual(self.read(fifo), 0x1e)
        self.write(ACK, 0x800)
        self.assertEqual(self.read(STATUS), 0)
        self.write(BLE + 0xec, 1)
        self.write(BLE + 0xf0, 624)
        self.command('clock_step 1000')
        self.assertEqual(self.read(STATUS), 0x800)
        self.write(ACK, 0x800)
        self.command('clock_step 1000000000')
        self.assertEqual(self.read(STATUS), 0)

    def test_advertising_event_and_invalid_table(self):
        table = 0x3fc90000
        self.write(BLE + 0x204, (table - 0x3fc00000) // 4)
        self.write(BLE + 0x2c4, 1)
        self.write(table, (4 << 16) | 0x2802)
        self.write(table + 4, 624 << 16)
        self.write(table + 8, (2000 << 16) | 0x200)
        self.write(MASK, 32)
        self.write(BLE + 0x100, 1 << 31)
        self.command('clock_step 1000000')
        self.assertEqual(self.read(RAW), 0)
        self.command('clock_step 3000000')
        self.assertEqual(self.read(STATUS), 32)
        self.assertEqual(self.read(table), (4 << 16) | 0x281a)
        self.write(ACK, 32)
        for invalid in (0, 1, 0x3ffff, 0xffffffff):
            self.write(BLE + 0x204, invalid)
            self.write(BLE + 0x100, 0xffffffff)
            self.command('clock_step 10000000')
            self.assertEqual(self.read(RAW), 0)

    def test_sleep_deadline_and_reset(self):
        self.write(MASK, 8)
        self.write(LP + 4, 20)
        self.write(LP, 1)
        self.command('clock_step 19999')
        self.assertEqual(self.read(RAW), 0)
        self.command('clock_step 1')
        self.assertEqual(self.read(STATUS), 8)
        self.assertEqual(self.read(LP + 8), 20)
        self.write(LP, 1)
        self.qmp('system_reset')
        self.command('clock_step 100000')
        self.assertEqual(self.read(RAW), 0)
        self.assertFalse(self.read(MATRIX) & (1 << 8))

    def test_timer_wrap_and_mask(self):
        # The last half-slot before zero is in the past across a wrap.
        self.write(BLE + 0xec, (1 << 28) - 1)
        self.write(BLE + 0xf0, 0)
        self.write(MASK, 0x800)
        self.command('clock_step 500')
        self.assertEqual(self.read(STATUS), 0x800)
        self.write(ACK, 0x800)
        # Only the low 28 bits of the coarse counter participate.
        self.write(BLE + 0xec, 1 << 28)
        self.write(BLE + 0xf0, 621)
        self.command('clock_step 999')
        self.assertEqual(self.read(RAW), 0)
        self.command('clock_step 1')
        self.assertEqual(self.read(STATUS), 0x800)
        self.write(ACK, 0x800)
        self.write(BLE + 0xec, 1)
        self.write(BLE + 0xf0, 624)
        self.write(MASK, 0)
        self.command('clock_step 1000000')
        self.assertEqual(self.read(RAW), 0)
