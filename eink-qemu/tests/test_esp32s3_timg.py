"""ESP32-S3 timer group dividers and the interrupt matrix status registers."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')

T0 = 0x6001f000
EN, INCREASE, DIVCNT_RST, ALARM_EN, USE_XTAL = 1 << 31, 1 << 30, 1 << 12, 1 << 10, 1 << 9
INTMATRIX = 0x600c2000
TG0_T0_SOURCE = 50
STATUS_1 = INTMATRIX + 99 * 4 + 4
TG0_T0_BIT = 1 << (TG0_T0_SOURCE - 32)


class Timg(boot.StockBootHarness):
    def counter(self):
        self.write(T0 + 0xc, 1)
        return self.read(T0 + 4) | (self.read(T0 + 8) << 32)

    def readb(self, addr):
        return int(self.command(f'readb {addr:#x}')[0], 0)

    def test_divider_zero_counts_at_clock_over_65536(self):
        for config, ticks in [(USE_XTAL, 61), (0, 123)]:
            with self.subTest(xtal=bool(config)):
                self.write(T0, 0)
                self.write(T0 + 0x18, 0)
                self.write(T0 + 0x20, 1)
                self.write(T0, EN | INCREASE | config)
                # Poll faster than the 1.6 ms tick: fractions must carry over.
                for _ in range(101):
                    self.command('clock_step 1000000')
                    self.counter()
                self.assertEqual(self.counter(), ticks)

    def test_divcnt_rst_keeps_counter_and_divider(self):
        config = EN | INCREASE | (80 << 13)
        self.write(T0, config)
        self.command('clock_step 1000000')
        self.assertEqual(self.counter(), 1000)
        self.write(T0, config | DIVCNT_RST)
        self.assertEqual(self.read(T0), config)
        self.assertEqual(self.counter(), 1000)
        self.command('clock_step 1000000')
        self.assertEqual(self.counter(), 2000)

    def test_alarm_time_and_interrupt_status(self):
        # 80 MHz / 3 has a 37.5 ns tick: 26666 ticks take 999975 ns.
        self.write(T0 + 0x70, 1)
        self.write(T0 + 0x10, 26666)
        self.write(T0, EN | INCREASE | ALARM_EN | (3 << 13))
        self.command('clock_step 999900')
        self.assertEqual(self.read(STATUS_1), 0)
        self.command('clock_step 100')
        self.assertEqual(self.read(STATUS_1), TG0_T0_BIT)
        # Narrow reads pick their own bytes of the 32-bit registers.
        self.assertEqual(self.readb(STATUS_1 + 2), TG0_T0_BIT >> 16)
        self.assertEqual(self.readb(STATUS_1 + 1), 0)
        self.write(INTMATRIX + TG0_T0_SOURCE * 4, 7)
        self.assertEqual(self.readb(INTMATRIX + TG0_T0_SOURCE * 4), 7)
        self.assertEqual(self.readb(INTMATRIX + TG0_T0_SOURCE * 4 + 1), 0)
        self.command(f'writeb {INTMATRIX + TG0_T0_SOURCE * 4 + 1:#x} 0x9')
        self.assertEqual(self.read(INTMATRIX + TG0_T0_SOURCE * 4), 7)
        # The timer forgets its alarm on reset, so the matrix must too.
        self.qmp('system_reset')
        self.assertEqual(self.read(STATUS_1), 0)
