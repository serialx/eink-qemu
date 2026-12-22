# SPDX-License-Identifier: GPL-2.0-or-later
"""Probe the S3 ROM backup engine independently of the Wi-Fi stack."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
BASE = 0x6001a000
MAC = 0x60033000
RAM = 0x3fc90000
START = 1 << 29
SAVE_ONE = (3 << 30) | (1 << 19)


class StickyBackupRegisters(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20

    def setUp(self):
        super().setUp()
        self.write(BASE + 4, MAC)
        self.write(BASE + 8, RAM)
        self.write(MAC, 0x12345678)

    def test_start_is_a_strobe(self):
        self.write(BASE, SAVE_ONE | START)
        self.assertEqual(self.read(RAM), 0x12345678)
        self.write(BASE + 0x28, 1)
        self.write(RAM, 0xabcdef01)
        # Read-modify-write the burst limit after completion.
        self.write(BASE, self.read(BASE) | (1 << 4))
        self.assertEqual(self.read(RAM), 0xabcdef01)
        self.assertEqual(self.read(BASE + 0x1c), 0)

    def test_async_driver_sees_done_on_both_cores(self):
        # S3 interrupt source 97 is bit 1 of interrupt status word 3.
        def pending(expected):
            self.assertEqual(self.read(BASE + 0x20), expected)
            for matrix in (0x600c2198, 0x600c2998):
                self.assertEqual(self.read(matrix) & 2, expected << 1)

        self.write(BASE, SAVE_ONE | START)
        self.assertEqual(self.read(BASE + 0x1c), 1)
        pending(0)
        self.write(BASE + 0x24, 1)
        pending(1)
        self.write(BASE + 0x24, 0)
        pending(0)
        self.write(BASE + 0x24, 1)
        pending(1)
        self.write(BASE + 0x28, 1)
        pending(0)

    def test_config_reset_and_read_only_fields(self):
        # S3 peri_backup_reg.h specifies a timeout of 50 and burst limit 8.
        expected = (50 << 9) | (8 << 4)
        with self.subTest('reset'):
            self.assertEqual(self.read(BASE), expected)
        with self.subTest('flow error'):
            self.write(BASE, 7)
            self.assertEqual(self.read(BASE) & 7, 0)
        with self.subTest('masked status'):
            self.write(BASE + 0x20, 3)
            self.assertEqual(self.read(BASE + 0x20), 0)
        with self.subTest('date'):
            self.assertEqual(self.read(BASE + 0xfc) & 0xfffffff, 0x2012300)

    def test_mapped_restore_does_not_overwrite_unselected_register(self):
        self.write(RAM, 0xaaaaaaaa)
        self.write(BASE + 0x0c, 2)  # select word 1 only
        self.write(BASE, (1 << 31) | START | (1 << 19) | 8)
        self.assertEqual(self.read(MAC), 0x12345678)
