# SPDX-License-Identifier: GPL-2.0-or-later
"""EEGOREAD A4 controller and BUSY wiring, with synthetic LUTs and no firmware."""
from pathlib import Path
import struct
import tempfile
import unittest

if __package__:
    from .test_panel_counters import Qtest, XTENSA
else:
    from test_panel_counters import Qtest, XTENSA


def group(*phases, repeat=1, ab=1, cd=1):
    """Signed frames, positive toward white. Zero skips a phase."""
    levels = [(0x80 if n > 0 else 0x40 if n else 0) | abs(n) for n in phases]
    return bytes([repeat, *levels, *([0] * (4 - len(levels))), ab, cd])


@unittest.skipUnless(XTENSA.exists(), 'build qemu-system-xtensa first')
class A4Panel(unittest.TestCase):
    def start(self, options=''):
        self.q = Qtest(self, XTENSA, 'esp32s3',
                       ('-device', 'uc8279c-a4,id=panel' + options))
        self.reset()
        self.command(0x04)
        self.wait_busy(self.q.prop('pon-ms') * 1_000_000)
        self.command(0, b'\x3f\x4a')
        self.command(0x61, struct.pack('>HH', 768, 600))

    def reset(self):
        self.q.pin('rst', 0)
        self.q.pin('rst', 1)
        self.q.pin('ssi-gpio-cs', 0)

    def command(self, cmd, data=b''):
        self.q.uc_command(cmd)
        for value in data:
            self.q.uc_command(value, data=True)

    def wave(self, length, *rows):
        self.assertEqual(len(rows), 5)
        for i, row in enumerate(rows):
            self.command(0x20 + i, row.ljust(length, b'\0'))

    def step(self, ns):
        self.q.command(f'clock_step {ns}')

    def wait_busy(self, ns):
        self.assertTrue(self.q.prop('busy'))
        self.step(ns - 1)
        self.assertTrue(self.q.prop('busy'))
        self.step(1)
        self.assertFalse(self.q.prop('busy'))

    def refresh(self, ns):
        count, elapsed = self.q.counters()
        self.command(0x12)
        self.wait_busy(ns)
        self.assertEqual(self.q.counters(), (count + 1, elapsed + ns))

    def screen(self, width=552, height=768):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'screen.ppm'
            self.q.qmp('screendump', device='panel', filename=str(path))
            fmt, size, maxval, rgb = path.read_bytes().split(b'\n', 3)
        self.assertEqual((fmt, size, maxval),
                         (b'P6', f'{width} {height}'.encode(), b'255'))
        self.assertEqual(len(rgb), width * height * 3)
        return lambda x, y: rgb[3 * (y * width + x)]

    def window(self, x, r, end):
        self.command(0x91)
        self.command(0x90, struct.pack('>HHHHB', x, x + 7, r, end, 1))

    def test_active_low_busy_on_gpio41(self):
        self.q = Qtest(self, XTENSA, 'eego_a4')
        self.assertEqual(self.q.prop('type'), 'uc8279c-a4')
        self.reset()

        def idle():
            inputs = int(self.q.command('readl 0x60004040')[0], 0)
            return bool(inputs & (1 << 9))

        self.assertTrue(idle())
        self.command(0x04)
        self.assertFalse(idle())
        self.wait_busy(40_000_000)
        self.assertTrue(idle())
        self.command(0, b'\x3f\x4a')
        self.wave(49, b'', b'', b'', group(-36), b'')
        self.command(0x12)
        self.assertFalse(idle())
        self.wait_busy(510_400_000)
        self.assertTrue(idle())
        self.command(0x02)
        self.assertFalse(idle())
        self.wait_busy(50_000_000)
        self.assertTrue(idle())

    def test_vcom_measured_on_mosi(self):
        self.q = Qtest(self, XTENSA, 'eego_a4')

        def read_vcom():
            self.command(0x81)
            self.q.pin('dc', 1)
            value = 0
            for _ in range(8):
                self.q.pin('sclk', 1)
                pins = int(self.q.command('readl 0x60004040')[0], 0)
                value = value * 2 + ((pins >> 13) & 1)  # GPIO45
                self.q.pin('sclk', 0)
            return value

        for _ in range(3):
            self.reset()
            self.command(0x04)
            self.wait_busy(40_000_000)
            self.command(0x80, b'\x10')
            self.assertFalse(self.q.prop('busy'))
            self.command(0x80, b'\x11')
            self.wait_busy(9_400_000_000)
            self.assertEqual(read_vcom(), 0x3a)
        self.command(0x80, b'\x01')
        self.wait_busy(4_700_000_000)
        self.command(0x80, b'\x11')
        self.step(1_000_000_000)
        self.reset()
        self.step(10_000_000_000)
        self.assertFalse(self.q.prop('busy'))
        self.assertEqual(read_vcom(), 0)
        self.assertEqual(self.q.counters(), (0, 0))

    def test_portrait_window_and_padding(self):
        self.start(',busy-ms=2')
        self.wave(49, b'', b'', group(7), group(-7), b'')
        self.command(0x50, b'\xd5')
        self.command(0x13, b'\x7f')
        self.refresh(2_000_000)
        pixel = self.screen()
        self.assertLess(pixel(0, 0), 20)
        self.assertGreater(pixel(0, 1), 235)
        self.window(760, 550, 552)
        self.command(0x10, b'\x01\x02\xff')
        self.command(0x13, b'\xfe\xfd\x00')
        self.refresh(2_000_000)
        pixel = self.screen()
        self.assertLess(pixel(550, 767), 20)
        self.assertLess(pixel(551, 766), 20)
        self.assertGreater(pixel(551, 767), 235)
        self.assertGreater(pixel(0, 767), 235)
        self.command(0x92)
        self.command(0x10, b'\x7f')
        self.command(0x13, b'\xff')
        self.refresh(2_000_000)
        self.assertGreater(self.screen()(0, 0), 235)

    def test_resolution_and_start(self):
        self.start(',portrait=off,animate=off,busy-ms=1')
        self.command(0x61, struct.pack('>HH', 8, 2))
        self.command(0x65, struct.pack('>HH', 16, 4))
        self.wave(42, b'', b'', b'', group(-8), b'')
        self.command(0x13, b'\x7f\xfe\x00')
        self.refresh(1_000_000)
        pixel = self.screen(768, 552)
        self.assertLess(pixel(16, 547), 20)
        self.assertLess(pixel(23, 546), 20)
        self.assertGreater(pixel(16, 545), 235)
        self.assertGreater(pixel(0, 551), 235)

    def test_absolute_and_transition_gray(self):
        self.start()
        self.command(0x10, b'\x33')
        self.command(0x13, b'\x55')
        # Put a black tail in group seven. A shorter upload must remove it.
        self.command(0x21, bytes(42) + group(-10))
        self.wave(42, b'', group(-9, 6), group(-9, 2),
                  group(-9, 4), group(-9))
        self.refresh(15 * 11_900_000 + 82_000_000)
        pixel = self.screen()
        black, dark, light, white = (pixel(0, y) for y in range(4))
        self.assertTrue(black < 20 < dark < light < 235 < white)
        self.command(0x50, b'\0')
        self.command(0x10, b'\x34')
        self.command(0x13, b'\x1f')
        self.wave(49, b'', b'', group(-12), group(-5), group(11))
        self.refresh(12 * 11_900_000 + 82_000_000)
        pixel = self.screen()
        self.assertEqual([pixel(0, y) for y in range(4)],
                         [black, dark, black, white])
        self.assertEqual(pixel(0, 5), white)
        self.assertTrue(dark < pixel(0, 4) < light)
        self.assertEqual(pixel(0, 4), pixel(0, 7))

    def test_gray_transition_with_second_lightening_pass(self):
        self.start(',busy-ms=1')
        self.command(0x50, b'\x00')
        self.command(0x10, b'\x9f')
        self.command(0x13, b'\x7f')
        # Reset both middle tones to black, then lighten both part-way.
        self.wave(49, b'', b'', group(-13), group(-13, 5), group(12))
        self.refresh(1_000_000)
        first = self.screen()
        self.assertEqual(first(0, 1), first(0, 2))
        # A second short pulse separates light from dark without clipping.
        self.command(0x10, b'\x00')
        self.command(0x13, b'\x20')
        self.wave(49, b'', b'', b'', group(2), b'')
        self.refresh(1_000_000)
        pixel = self.screen()
        black, dark, light, white = (pixel(0, y) for y in range(4))
        self.assertTrue(black < dark < light < white)
        self.assertEqual(first(0, 1), dark)

    def test_held_black_and_gray_window(self):
        self.start(',busy-ms=1')
        self.command(0x50, b'\xd7')
        # Short drive so that another black pulse would be visible.
        self.wave(49, b'', b'', group(8), group(-3), b'')
        self.command(0x13, b'\x3f')
        self.refresh(1_000_000)
        held = self.screen()(0, 0)
        self.assertTrue(20 < held < 235)
        # Menu update: hold 00 and 11, drive 01 and 10.
        self.command(0x10, b'\x3f')
        self.command(0x13, b'\x5f')
        self.refresh(1_000_000)
        panel = self.screen()
        self.assertEqual([panel(0, i) for i in range(4)],
                         [held, 239, held, 239])
        # A Gray3 window uses 00 outside its unaligned edges.
        self.command(0x50, b'\0')
        self.command(0x10, b'\x60')
        self.command(0x13, b'\x20')
        self.wave(49, b'', b'', group(-12), b'', group(12))
        self.refresh(1_000_000)
        panel = self.screen()
        self.assertEqual([panel(0, i) for i in range(4)],
                         [held, 16, 239, 239])

    def test_double_half_clear_before_four_gray(self):
        self.start()
        self.command(0x50, b'\x97')
        self.command(0x13, b'\x00')
        self.wave(49, b'', b'', group(31), group(-31), b'')
        for _ in range(2):
            self.refresh(450_900_000)
            self.assertEqual(self.screen()(0, 0), 16)
        self.reset()
        self.command(0x04)
        self.wait_busy(40_000_000)
        self.command(0, b'\x3f\x4a')
        self.command(0x10, b'\x33')
        self.command(0x13, b'\x55')
        self.wave(42, b'', group(59), group(-12, 4),
                  group(-12, 5), group(-12))
        self.refresh(784_100_000)
        panel = self.screen()
        a, b, c, d = (panel(0, y) for y in range(4))
        self.assertTrue(a < 20 < b < c < 235 < d)
        self.assertAlmostEqual(b, 82, delta=2)
        self.assertAlmostEqual(c, 156, delta=2)
        self.wave(42, b'', group(50), group(-12, 2),
                  group(-12, 4), group(-12))
        self.refresh(677_000_000)
        stock = self.screen()
        self.assertTrue(a < stock(0, 1) < 21)
        self.assertEqual(stock(0, 2), b)

    def test_new_only_and_inverse_old_with_turbo(self):
        self.start(',busy-ms=1,pon-ms=1,pof-ms=1,frame-us=1,ghosting=on')
        self.wave(49, b'', b'', group(16), group(-16), b'')
        # Equal plane bits select hold banks when DDX uses both planes.
        self.command(0x10, b'\x00')
        self.command(0x13, b'\x00')
        self.command(0x50, b'\xd5')
        self.refresh(1_000_000)
        self.assertGreater(self.screen()(0, 0), 235)
        # NEW alone drives the same pixels even with equal bits.
        self.command(0x50, b'\xd7')
        self.refresh(1_000_000)
        self.assertLess(self.screen()(0, 0), 20)
        # Seed OLD to the inverse to force a differential update.
        self.command(0x50, b'\xd5')
        self.command(0x10, b'\x00')
        self.command(0x13, b'\xff')
        self.refresh(1_000_000)
        self.assertGreater(self.screen()(0, 0), 235)

    def test_reference_durations(self):
        self.start(',animate=off')
        for length, frames, ns in ((42, 25, 379_500_000),
                                   (49, 36, 510_400_000),
                                   (49, 62, 819_800_000)):
            self.wave(length, b'', b'', b'', group(-frames), b'')
            self.refresh(ns)

    def test_supply_cut_preserves_ink_and_clears_controller(self):
        self.start(',busy-ms=100,ghosting=on,drift=1000,drift-s=1')
        self.command(0x50, b'\xd7')
        self.wave(49, b'', b'', group(12), group(-12), b'')
        self.command(0x13, b'\x7f')
        self.refresh(100_000_000)
        self.assertLess(self.screen()(0, 0), 20)
        before = self.q.counters()
        self.command(0x13, b'\xff')
        self.command(0x12)
        self.step(25_000_000)
        self.assertTrue(self.q.prop('busy'))
        shade = self.screen()(0, 0)
        self.assertTrue(20 < shade < 235)
        self.q.pin('power', 0)
        self.assertFalse(self.q.prop('busy'))
        self.command(0x04)  # SPI cannot restore a disconnected supply.
        self.assertFalse(self.q.prop('busy'))
        self.step(10_000_000_000)
        self.q.pin('power', 1)
        self.assertEqual(self.screen()(0, 0), shade)
        self.assertEqual(self.q.counters(), before)
        self.command(0x12)  # PON was lost.
        self.assertFalse(self.q.prop('busy'))
        self.command(0x04)
        self.wait_busy(40_000_000)
        self.refresh(100_000_000)
        self.assertGreater(self.screen()(0, 0), 235)

    def test_pll_power_sleep_and_reset(self):
        self.start()
        self.command(0x30, b'\x01')
        self.wave(49, group(1, -1, repeat=2, ab=3), b'', b'', group(-10), b'')
        self.refresh(12 * 95_200_000 + 82_000_000)
        self.command(0x30, b'\x0f')
        self.refresh(12 * 11_900_000 + 82_000_000)
        self.command(0x02)
        self.wait_busy(50_000_000)
        self.command(0x12)
        self.assertFalse(self.q.prop('busy'))
        self.command(0x07, b'\xa5')
        self.command(0x04)
        self.assertFalse(self.q.prop('busy'))
        self.reset()
        self.command(0x04)
        self.wait_busy(40_000_000)
        self.command(0x13, b'\x00')
        before = self.q.counters()
        self.command(0x12)
        self.step(20_000_000)
        self.assertTrue(self.q.prop('busy'))
        self.reset()
        self.assertFalse(self.q.prop('busy'))
        interrupted = self.screen()(0, 0)
        self.step(2_000_000_000)
        self.assertEqual(self.q.counters(), before)
        self.assertEqual(self.screen()(0, 0), interrupted)


if __name__ == '__main__':
    unittest.main()
