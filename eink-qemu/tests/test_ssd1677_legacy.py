"""X4 legacy pictures and Picco SSD1677 waveform updates."""
from importlib import import_module
from pathlib import Path
import tempfile
import unittest

panels = import_module('eink-qemu.tests.test_panel_counters')
BLACK, DARK, LIGHT, WHITE = 16, 96, 168, 240


class LegacyPictures(unittest.TestCase):
    def check_pictures(self, exe, board):
        q = panels.Qtest(self, exe, board)
        q.pin('rst', 0)
        q.pin('rst', 1)
        q.pin('ssi-gpio-cs', 0)

        def send(cmd, *args):
            q.uc_command(cmd)
            for value in args:
                q.uc_command(value, data=True)

        def plane(cmd, value):
            send(0x4e, 0, 0)
            send(0x4f, 0, 0)
            send(cmd, value)

        def activate(control, first_column=(), rest=BLACK):
            send(0x22, control)
            send(0x20)
            q.command('clock_step 300000000')
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'picture.ppm'
                q.qmp('screendump', device='panel', filename=str(path))
                magic, shape, limit, pixels = path.read_bytes().split(b'\n', 3)
            self.assertEqual((magic, shape, limit), (b'P6', b'480 800', b'255'))
            expected = bytearray([rest]) * (480 * 800 * 3)
            for y, shade in enumerate(first_column):
                offset = y * 480 * 3
                expected[offset:offset + 3] = bytes([shade]) * 3
            self.assertTrue(pixels == expected, f'{board} R22h={control:02x}')

        send(0x12)
        q.command('clock_step 3000000')
        send(0x46, 0)
        q.command('clock_step 6000000')
        send(0x1a, 0x67, 0)
        activate(0xc0)  # power only, main draws even without a display stage
        self.assertEqual(q.counters(), (0, 0))
        activate(0xd7)  # forced temperature does not select four-gray OTP
        send(0x47, 0)
        q.command('clock_step 6000000')
        plane(0x24, 0x80)
        activate(0xf7, [WHITE])  # full
        plane(0x24, 0x50)
        activate(0xcf, [BLACK, WHITE, BLACK, WHITE])  # fast

        # CrossPoint's differential text overlay from test_ssd1677_protocol.
        lut = bytearray(105)
        lut[10:13] = [0x54, 0x54, 0x40]
        lut[20:23] = [0xaa, 0xa0, 0xa8]
        lut[30:33] = [0xa2, 0x22, 0x20]
        plane(0x24, 0x05)
        plane(0x26, 0x06)
        send(0x32, *lut)
        activate(0xcc, [BLACK, WHITE, BLACK, WHITE, BLACK, DARK, LIGHT, BLACK])

        # The X4 factory table ends code 0 white and code 3 black.
        lut = bytearray(105)
        lut[1:3] = (0x4a, 0x88)
        lut[10:12] = (0x80, 0x62)
        lut[20:22] = (0x88, 0x60)
        lut[30:33] = (0xa8, 0x44, 0x04)
        lut[50:63] = (8, 11, 2, 3, 0, 12, 2, 7, 2, 0, 1, 0, 2)
        lut[99:] = (1, 0x22, 0x22, 0x22, 0x22, 0x22)
        send(0x47, 0x80)  # code 2 outside the first eight pixels
        q.command('clock_step 6000000')
        plane(0x24, 0x55)
        plane(0x26, 0x33)
        send(0x32, *lut)
        send(0x03, 0x17)
        send(0x04, 0x41, 0xa8, 0x32)
        send(0x2c, 0x30)
        send(0x3c, 0xc0)
        send(0x21, 0)
        activate(0xcc, [WHITE, LIGHT, DARK, BLACK] * 2, rest=DARK)
        plane(0x24, 0x50)
        activate(0xd7, [BLACK, WHITE, BLACK, WHITE])  # OTP is still B/W

    @unittest.skipUnless(panels.RISCV.exists(), 'build qemu-system-riscv32 first')
    def test_x4(self):
        self.check_pictures(panels.RISCV, 'x4')


@unittest.skipUnless(panels.XTENSA.exists(), 'build qemu-system-xtensa first')
class PiccoPictures(unittest.TestCase):
    def setUp(self):
        self.q = panels.Qtest(self, panels.XTENSA, 'picco')
        self.q.pin('rst', 0)
        self.q.pin('rst', 1)
        self.q.pin('ssi-gpio-cs', 0)

    def send(self, cmd, *args):
        self.q.uc_command(cmd)
        for value in args:
            self.q.uc_command(value, data=True)

    def plane(self, cmd, value):
        # Picco starts at RAM row 479. Only the first eight pixels matter.
        self.send(0x11, 1)
        self.send(0x44, 0, 0, 0x1f, 3)
        self.send(0x45, 0xdf, 1, 0, 0)
        self.send(0x4e, 0, 0)
        self.send(0x4f, 0xdf, 1)
        self.send(cmd, value)

    def pixels(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'page.ppm'
            self.q.qmp('screendump', device='panel', filename=str(path))
            data = path.read_bytes().split(b'\n', 3)[3]
        return [data[(y * 480 + 479) * 3] for y in range(8)]

    def test_picco(self):
        self.plane(0x24, 0x55)
        self.send(0x22, 0xc0)  # power only
        self.send(0x20)
        self.q.command('clock_step 300000000')
        self.assertEqual(self.q.counters(), (0, 0))
        self.assertEqual(self.pixels(), [WHITE] * 8)

        self.send(0x1a, 0x67, 0)  # no inverted gray OTP on Picco
        self.send(0x22, 0xd7)
        self.send(0x20)
        self.plane(0x24, 0xff)  # ignored during BUSY
        self.q.command('clock_step 299999999')
        self.assertTrue(self.q.prop('busy'))
        self.assertEqual(self.pixels(), [WHITE] * 8)
        self.q.command('clock_step 1')
        self.assertFalse(self.q.prop('busy'))
        self.assertEqual(self.pixels(), [BLACK, WHITE] * 4)

    def test_crosspoint_page_turn(self):
        # CrossPoint 2.1.0 on DEPG0397. The row for unchanged white
        # drives two white frames instead of staying idle.
        lut = bytearray(105)
        lut[:2] = (0x15, 0x54)
        lut[11] = 0x80
        lut[20:22] = (0xa9, 0x40)
        lut[30:32] = (0x0a, 0xaa)
        lut[50:60] = (3, 1, 2, 2, 0, 2, 8, 2, 8, 0)
        lut[100:] = (0x22,) * 5

        def page(bw, red):
            self.plane(0x24, bw)
            self.plane(0x26, red)
            self.send(0x32, *lut)
            self.send(0x03, 0x17)
            self.send(0x04, 0x41, 0xa8, 0x32)
            self.send(0x2c, 0x30)
            self.send(0x3c, 0xc0)
            self.send(0x21, 0)
            self.send(0x22, 0xcc)
            self.send(0x20)
            self.q.command('clock_step 300000000')
            return self.pixels()

        # RED:BW selects black (00), held white (01), AA (10), white (11).
        first = page(0x33, 0x77)
        second = page(0xcf, 0xdc)
        self.assertEqual(second, [WHITE, WHITE, BLACK, DARK] + [WHITE] * 4)
        self.assertEqual(first, [BLACK, DARK, WHITE, WHITE] * 2)
