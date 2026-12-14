# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise ESP32-C3 SYSTEM reset pulses without a board reset."""
import importlib
import unittest

base = importlib.import_module('eink-qemu.tests.test_gpio_reset')
RESET = 0x600c0018
TIMER = 0x60023000


@unittest.skipUnless(base.QEMU.exists(), 'build qemu-system-riscv32 first')
class PeripheralReset(unittest.TestCase):
    setUp = base.GPIOReset.setUp
    stop = base.GPIOReset.stop
    qmp = base.GPIOReset.qmp
    command = base.GPIOReset.command
    read = base.GPIOReset.read
    write = base.GPIOReset.write

    def count(self):
        self.write(TIMER + 4, 1 << 30)
        return self.read(TIMER + 0x44)

    def test_systimer_origin_and_pending_alarm(self):
        self.write(TIMER + 0x34, (1 << 30) | 1600)
        self.write(TIMER + 0x50, 1)
        self.write(TIMER + 0x64, 1)
        self.write(TIMER, (1 << 30) | (1 << 24))
        self.command('clock_step 200000')
        self.assertEqual(self.count(), 3200)
        self.assertEqual(self.read(TIMER + 0x68), 1)
        self.write(RESET, 1 << 29)
        self.write(RESET, 0)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.read(TIMER + 0x64), 0)
        self.assertEqual(self.read(TIMER + 0x68), 0)
        self.command('clock_step 300000')
        self.assertEqual(self.count(), 4800)
        self.assertEqual(self.read(TIMER + 0x68), 0)

    def test_independent_reset_bits(self):
        # UART dividers, timer group interrupt enables, TWAI mode,
        # USB interrupt enable and SAR ADC configuration.
        for bit, addr, value in [(2, 0x60000014, 123), (5, 0x60010014, 123),
                                 (13, 0x6001f070, 1), (15, 0x60020070, 1),
                                 (13, 0x6001f010, 42), (15, 0x60020018, 72),
                                 (19, 0x6002b000, 0), (23, 0x60043010, 1),
                                 (28, 0x60040000, 1)]:
            with self.subTest(bit=bit):
                initial = self.read(addr)
                self.write(addr, value)
                self.assertNotEqual(self.read(addr), initial)
                self.write(RESET, 1 << 29)
                self.assertEqual(self.read(RESET), 1 << 29)
                self.assertNotEqual(self.read(addr), initial)
                self.write(RESET, self.read(RESET) | (1 << bit))
                self.write(RESET, 0)
                self.assertEqual(self.read(addr), initial)

    def test_board_reset_clears_latch(self):
        self.write(RESET, 1 << 29)
        self.qmp('system_reset')
        self.assertEqual(self.read(RESET), 0)
        self.command('clock_step 1000000')
        self.assertEqual(self.count(), 16000)
        self.write(RESET, 1 << 29)
        self.assertEqual(self.count(), 0)
