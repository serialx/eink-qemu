"""SSD1677 pictures on X4 and Picco, compared to main at db5ac71c59."""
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

        def activate(control, first_column=()):
            send(0x22, control)
            send(0x20)
            q.command('clock_step 300000000')
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'picture.ppm'
                q.qmp('screendump', device='panel', filename=str(path))
                magic, shape, limit, pixels = path.read_bytes().split(b'\n', 3)
            self.assertEqual((magic, shape, limit), (b'P6', b'480 800', b'255'))
            expected = bytearray([BLACK]) * (480 * 800 * 3)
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

    @unittest.skipUnless(panels.RISCV.exists(), 'build qemu-system-riscv32 first')
    def test_x4(self):
        self.check_pictures(panels.RISCV, 'x4')

    @unittest.skipUnless(panels.XTENSA.exists(), 'build qemu-system-xtensa first')
    def test_picco(self):
        self.check_pictures(panels.XTENSA, 'picco')
