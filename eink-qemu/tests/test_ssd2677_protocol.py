"""Sticky panels on an isolated SPI chip select, with no guest firmware."""
from pathlib import Path
import select
import tempfile
import unittest

if __package__:
    from .test_panel_counters import Qtest, XTENSA, PANEL
else:
    from test_panel_counters import Qtest, XTENSA, PANEL


PROBE = '/machine/peripheral/probe'
BLACK, DARK, LIGHT, WHITE = 0x10, 0x60, 0xa8, 0xf0


class Panel(Qtest):
    """Use a spare CS on Picco. Keep its onboard display deselected."""
    def __init__(self, case, model='ssd2677', irq='busy', props=''):
        self.line = 0
        super().__init__(case, XTENSA, 'picco',
                         ['-device', f'{model},id=probe,cs=7,bus=spi{props}'])
        # Both controllers can export a bus called "spi".
        self.spi_base = {'/machine/soc/spi2/spi': 0x60024000,
                         '/machine/soc/spi3/spi': 0x60025000}[self.prop('parent_bus')]
        self.command(f'set_irq_in {PANEL} ssi-gpio-cs 0 1')
        self.command(f'irq_intercept_out {PROBE} {irq}')
        self.pin('ssi-gpio-cs', 0)
        self.reset()

    def command(self, text):
        self.proc.stdin.write(text + '\n')
        self.proc.stdin.flush()
        self.case.assertTrue(select.select([self.proc.stdout], [], [], 5)[0], text)
        reply = self.proc.stdout.readline().split()
        while reply[:1] == ['IRQ']:
            self.line = int(reply[1] == 'raise')
            reply = self.proc.stdout.readline().split()
        self.case.assertEqual(reply[:1], ['OK'], (text, reply))
        return reply[1:]

    def prop(self, name):
        return self.qmp('qom-get', path=PROBE, property=name)

    def pin(self, name, value):
        self.command(f'set_irq_in {PROBE} {name} 0 {value}')

    def advance(self, ns):
        self.command(f'clock_step {ns}')

    def reset(self):
        self.pin('rst', 0)
        self.pin('rst', 1)
        self.advance(10000000)

    def send(self, cmd, *data):
        self.uc_command(cmd)
        for value in data:
            self.uc_command(value, data=True)

    def read_gpio(self):
        self.pin('dc', 1)
        value = 0
        for _ in range(8):
            value = 2 * value + self.line
            self.pin('sclk', 1)
            self.case.assertEqual(self.line, value & 1)
            self.pin('sclk', 0)
        return value

    def spi(self, data, dc=1, read=False):
        self.pin('dc', dc)
        self.write(self.spi_base + 0x10, 1 << (28 if read else 27))
        for i in range(0, len(data), 64):
            part = data[i:i+64]
            for j in range(0, len(part), 4):
                self.write(self.spi_base + 0x98 + j, int.from_bytes(part[j:j+4], 'little'))
            self.write(self.spi_base + 0x1c, 8 * len(part) - 1)
            self.write(self.spi_base, 1 << 24)
            self.advance(100000)
        if read:
            return int(self.command(f'readl {self.spi_base + 0x98:#x}')[0], 0) & 255

    def latch(self, bank):
        self.send(0xe0, 0x12)
        self.send(0xe6, bank)
        self.send(0xa5)
        self.case.assertTrue(self.prop('busy'))
        self.advance(2000000)
        self.case.assertFalse(self.prop('busy'))

    def power_on(self):
        self.send(4)
        self.advance(10000000)

    def refresh(self, duration):
        before, total = self.counters()
        self.send(0x12, 0)
        self.case.assertTrue(self.prop('busy'))
        self.case.assertEqual(self.line, 0)
        self.advance(duration - 1)
        self.case.assertTrue(self.prop('busy'))
        self.advance(1)
        self.case.assertEqual(self.line, 1)
        self.case.assertEqual(self.counters(), (before + 1, total + duration))

    def pixels(self, *points, size=(480, 800)):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'screen.ppm'
            self.qmp('screendump', device='probe', filename=str(path))
            with path.open('rb') as f:
                self.case.assertEqual(f.readline().strip(), b'P6')
                self.case.assertEqual(tuple(map(int, f.readline().split())), size)
                self.case.assertEqual(f.readline().strip(), b'255')
                data = f.read()
        return [data[3 * (y * size[0] + x)] for x, y in points]


@unittest.skipUnless(XTENSA.exists(), 'build qemu-system-xtensa first')
class StickyPanels(unittest.TestCase):
    def test_ssd2677_psr_shutdown_disables_power_commands(self):
        q = Panel(self)
        q.send(0, 0x2d, 9)  # SHD_N clear
        q.advance(2000000)
        q.send(4)
        self.assertFalse(q.prop('busy'))
        q.send(2)
        self.assertFalse(q.prop('busy'))
        q.send(0, 0x2f, 9)
        q.advance(1000000)
        q.send(4)
        self.assertTrue(q.prop('busy'))

    def test_identity_gpio_and_spi(self):
        for model, revision in [('ssd1677', [255]), ('ssd2677', [7, 1, 1])]:
            with self.subTest(model=model):
                q = Panel(self, model, 'sda-out')
                q.send(0x70)
                self.assertEqual([q.read_gpio() for _ in revision], revision)
                self.assertEqual(q.read_gpio(), 255)
                q.spi(b'\x70', dc=0)
                q.pin('ssi-gpio-cs', 1)
                self.assertEqual(q.line, 1)
                q.pin('ssi-gpio-cs', 0)
                self.assertEqual(q.spi(b'\0', read=True), revision[0])

    def test_ssd2677_psr_soft_reset_clears_power(self):
        q = Panel(self, props=',busy-ms=3')
        q.power_on()
        q.send(0, 0x2e, 9)  # RST_N clear
        self.assertTrue(q.prop('busy'))
        q.advance(2000000)
        self.assertFalse(q.prop('busy'))
        q.send(0x12)
        q.advance(5000000)
        self.assertEqual(q.counters(), (0, 0))
        q.power_on()
        q.refresh(3000000)

    def test_portrait_matches_ssd1677(self):
        q = Panel(self, 'ssd1677')
        self.assertEqual(q.line, 0)
        q.send(0x11, 3)
        q.send(0x24, 0x7f)
        q.send(0x20)
        self.assertEqual(q.line, 1)
        q.advance(300000000)
        self.assertEqual(q.line, 0)
        points = [(0, 0), (0, 1), (479, 0), (0, 799)]
        expected = [BLACK, WHITE, WHITE, WHITE]
        self.assertEqual(q.pixels(*points), expected)
        q = Panel(self)
        q.send(0, 0x2f, 0x0e)
        q.advance(1000000)
        q.send(0x61, 3, 32, 2, 168)
        q.latch(0xee)
        q.send(0x10, 0x3f)
        q.power_on()
        q.refresh(90 * 16667000)
        self.assertEqual(q.pixels(*points), expected)

    def test_ssd2677_gpio_temperature_waits_for_ready(self):
        q = Panel(self, irq='sda-out')
        q.send(0x40)
        self.assertTrue(q.prop('busy'))
        self.assertEqual(q.read_gpio(), 255)  # SDA released during conversion
        q.pin('sclk', 1)
        q.pin('sclk', 0)
        q.advance(2000000)
        self.assertEqual(q.line, 0)  # First bit ready without toggling D/C
        self.assertEqual(q.read_gpio(), 25)
        self.assertEqual(q.read_gpio(), 0)

    def test_complete_stream_and_scan_direction(self):
        q = Panel(self, props=',busy-ms=1')
        q.send(0x61, 3, 32, 2, 168)
        q.latch(0xee)
        frame = bytearray([255] * (800 * 480 // 4))
        frame[0], frame[199], frame[200], frame[-1] = 0x3f, 0xfc, 0xcf, 0xf3
        q.send(0x10)
        q.spi(frame)
        q.power_on()
        q.refresh(1000000)
        points = [(0, 0), (0, 799), (1, 1), (479, 798), (479, 799)]
        self.assertEqual(q.pixels(*points), [BLACK] * 4 + [WHITE])
        q.reset()
        q.send(0, 0x27, 9)
        q.advance(1000000)
        # In forward scan the visible gates begin at address 200.
        q.send(0x83, 0, 0, 0, 7, 0, 200, 0, 200, 1)
        q.send(0x10, 0x3f, 0xff)
        q.power_on()
        q.refresh(1000000)
        self.assertEqual(q.pixels((479, 0), (479, 1), (0, 0)),
                         [BLACK, WHITE, BLACK])

    def test_ssd1677_sleep_asserts_busy_until_reset(self):
        q = Panel(self, 'ssd1677', props=',waveform-drive=on')
        q.send(0x10, 3)
        q.advance(10000000)
        self.assertTrue(q.prop('busy'))
        self.assertEqual(q.line, 1)
        q.reset()
        self.assertFalse(q.prop('busy'))
        self.assertEqual(q.line, 0)

    def test_latch_gray_and_full_frame_difference(self):
        q = Panel(self, props=',frame-us=1000')
        q.power_on()
        q.send(0xe6, 0xfa)  # missing E0
        q.send(0xa5)
        self.assertFalse(q.prop('busy'))
        q.send(0xe0, 0x12)
        q.send(0xe6, 0xfa)  # staged, not latched
        q.send(0x10, 0x1b)
        points = [(0, i) for i in range(4)]
        q.refresh(90000000)
        self.assertEqual(q.pixels(*points), [BLACK, WHITE, BLACK, WHITE])
        q.latch(0xfa)
        q.refresh(96000000)
        self.assertEqual(q.pixels(*points), [BLACK, DARK, LIGHT, WHITE])
        q.latch(0x19)
        q.send(0x10, 0x72)  # 01 drives white, 11/00 hold, 10 drives black
        q.refresh(24000000)
        self.assertEqual(q.pixels(*points), [WHITE, DARK, LIGHT, BLACK])

    def test_ssd1677_reset_restores_display_stage(self):
        q = Panel(self, 'ssd1677', props=',waveform-drive=on,busy-ms=3')
        q.send(0x22, 0xc0)  # Enable clock and analog without updating.
        q.reset()
        q.send(0x20)
        q.advance(3000000)
        self.assertEqual(q.counters(), (1, 3000000))

    def test_window_stride_clipping_and_landscape(self):
        q = Panel(self, props=',portrait=off,busy-ms=2')
        q.latch(0xfa)
        q.send(0x83, 1, 8, 1, 15, 1, 0, 1, 1, 1)
        q.send(0x10, 0x1b, 0xfc, 0xff, 0xfe, 0)
        q.power_on()
        q.refresh(2000000)
        points = [(263, 223), (264, 223), (271, 223), (271, 222),
                  (272, 222), (264, 221)]
        expected = [WHITE, BLACK, BLACK, LIGHT, WHITE, WHITE]
        self.assertEqual(q.pixels(*points, size=(800, 480)), expected)
        q.send(0x83, 255, 255, 0, 1, 0, 0, 0, 0, 1)
        q.send(0x10, 0)
        q.refresh(2000000)
        self.assertEqual(q.pixels(*points, size=(800, 480)), expected)

    def test_ssd1677_aborted_frame_keeps_shown_image(self):
        q = Panel(self, 'ssd1677', props=',waveform-drive=on,busy-ms=3')
        q.send(0x12)
        q.advance(3000000)
        q.send(0x24, 0)
        q.send(0x20)
        q.reset()
        self.assertEqual(q.counters(), (0, 0))
        self.assertEqual(q.pixels((0, 0)), [WHITE])

    def test_ssd1677_overlay_preserves_base_during_power_changes(self):
        q = Panel(self, 'ssd1677', props=',busy-ms=1,waveform-drive=on')
        points = [(0, i) for i in range(4)]

        def activate(control):
            q.send(0x22, control)
            q.send(0x20)
            q.advance(1000000)

        def plane(cmd, value):
            q.send(0x4e, 0, 0)
            q.send(0x4f, 0, 0)
            q.send(cmd, value)

        q.send(0x11, 3)
        plane(0x24, 0x1f)
        activate(0xf7)
        base = [BLACK, BLACK, BLACK, WHITE]
        self.assertEqual(q.pixels(*points), base)
        # RED:BW masks 00, 11, 10, 00. Lighten 11 by one step, 10 by two.
        plane(0x24, 0x40)
        plane(0x26, 0x60)
        lut = bytearray(105)
        lut[20], lut[30] = 0xa0, 0x80
        lut[50:52] = bytes([2, 2])
        q.send(0x32)
        q.spi(lut)
        activate(0xc0)
        self.assertEqual(q.pixels(*points), base)
        activate(0x0c)
        expected = [BLACK, DARK, LIGHT, WHITE]
        self.assertEqual(q.pixels(*points), expected)
        activate(0x03)
        self.assertEqual(q.pixels(*points), expected)

    def test_ssd1677_legacy_preserves_temperature_behavior(self):
        q = Panel(self, 'ssd1677', props=',busy-ms=3')
        q.send(0x46, 0)
        q.advance(6000000)
        q.send(0x1a, 0x67, 0)
        q.send(0x22, 0xd7)
        q.send(0x20)
        q.advance(3000000)
        self.assertEqual(q.pixels((0, 0)), [BLACK])

    def test_ssd2677_overlay_after_base_and_reset(self):
        q = Panel(self, props=',frame-us=1000')
        q.latch(0xee)
        q.send(0x10, 0x03)
        q.power_on()
        q.refresh(90000000)
        q.reset()
        q.send(0x10, 0x18)  # packed masks 00, 01, 10, 00
        # One short and one long drive on the middle rows. The two
        # outside rows hold, leaving the base black and white intact.
        lut = bytearray([255] * 535)
        for row, drive in [(2, 0xdf), (3, 0xd7)]:
            offset = 7 + 88 * row
            lut[offset:offset+5] = bytes([0xef, drive, 0xff, 0x7f, 0x7f])
        q.send(0x20)
        q.spi(lut)
        q.power_on()
        q.refresh(4000000)
        self.assertEqual(q.pixels(*[(0, i) for i in range(4)]),
                         [BLACK, DARK, LIGHT, WHITE])

    def test_ssd1677_legacy_preserves_power_activation_picture(self):
        q = Panel(self, 'ssd1677', props=',busy-ms=3')
        q.send(0x46, 0)
        q.advance(6000000)
        q.send(0x22, 0xc0)
        q.send(0x20)
        q.advance(3000000)
        self.assertEqual(q.counters(), (0, 0))
        self.assertEqual(q.pixels((0, 0)), [BLACK])

    def test_uploaded_waveforms(self):
        for model in ('ssd1677', 'ssd2677'):
            with self.subTest(model=model):
                self.check_drive(model)

    def check_drive(self, model):
        is1677 = model == 'ssd1677'
        props = ',waveform-drive=on,busy-ms=1' if is1677 else ',frame-us=1000'
        q = Panel(self, model, props=props)
        pixels = [(0, i) for i in range(16)]
        shades = [BLACK, DARK, LIGHT, WHITE]

        def plane(cmd, *values):
            q.send(0x4e, 0, 0)
            q.send(0x4f, 0, 0)
            q.send(cmd, *values)

        def activate(control):
            q.send(0x22, control)
            q.send(0x20)
            q.advance(1000000)

        def count(n):
            return 255 ^ sum((n >> i & 1) << pos
                             for i, pos in enumerate((4, 7, 6, 1, 0, 3)))

        if is1677:
            q.send(0x44, 0, 0, 15, 0)
            q.send(0x11, 3)
        else:
            q.power_on()

        def drive(groups, expected):
            # Seed every selector with all four shades using the OTP bank.
            if is1677:
                plane(0x24, 0xcc, 0xcc)
                plane(0x26, 0xaa, 0xaa)
                q.send(0x1a, 0x67, 0)
                activate(0xd7)
                plane(0x24, 0x0f, 0x0f)
                plane(0x26, 0, 0xff)
                lut = bytearray(105)
            else:
                q.latch(0xfa)
                q.send(0x10, 0x1b, 0x1b, 0x1b, 0x1b)
                q.refresh(96000000)
                q.send(0x10, 0, 0x55, 0xaa, 0xff)
                lut = bytearray([255] * 535)
            self.assertEqual(q.pixels(*pixels), shades * 4)
            total = 0
            for group, (frames, repeats, signs) in enumerate(groups):
                total += frames * repeats
                for code, sign in enumerate(signs):
                    if is1677:
                        lut[10 * code + group] = {0: 0, 1: 0x80, -1: 0x40}[sign]
                        lut[50 + group * 5] = frames
                        lut[54 + group * 5] = repeats - 1
                    else:
                        offset = 7 + 88 * (code + 1) + 11 * group
                        lut[offset] = count(repeats)
                        lut[offset + 1] = {0: 255, 1: 0xdf, -1: 0xfb}[sign]
                        lut[offset + 3] = count(frames)
            q.send(0x32 if is1677 else 0x20)
            q.spi(lut)
            if is1677:
                activate(0xcc)
            else:
                q.refresh(total * 1000000)
            self.assertEqual(q.pixels(*pixels),
                             [shades[int(i)] for i in expected])

        # No drive, short drives in both directions, compensated pulses.
        drive([(1, 2, (0, 1, -1, 1)), (2, 1, (0, 0, 0, -1))],
              '0123' '1233' '0012' '0123')
        # Full swings erase history. Short reverse pulses leave gray.
        drive([(4, 2, (-1, 1, -1, 1)), (2, 1, (0, 0, 1, -1))],
              '0000' '3333' '1111' '2222')

    def test_cold_supply_preserves_only_glass_and_metrics(self):
        for model in ('ssd1677', 'ssd2677'):
            with self.subTest(model=model):
                is1677 = model == 'ssd1677'
                props = ',busy-ms=10'
                if is1677:
                    props += ',waveform-drive=on'
                q = Panel(self, model, props=props)
                refresh = 0x20 if is1677 else 0x12
                write = 0x24 if is1677 else 0x10
                if is1677:
                    q.send(0x12)
                    q.advance(2000000)
                    q.send(0x22, 0xf7)  # full update for both strokes
                else:
                    q.power_on()
                q.send(write, 0)
                q.send(refresh)
                q.advance(10000000)
                self.assertEqual(q.pixels((0, 0), (0, 1)), [BLACK, BLACK])
                completed = q.counters()

                # Change just the first pixel, then cut VDD during the drive.
                if is1677:
                    q.send(0x4e, 0, 0)
                q.send(write, 0x80 if is1677 else 0xc0)
                q.send(refresh)
                q.advance(5000000)
                self.assertTrue(q.prop('busy'))
                q.pin('power', 0)
                q.pin('rst', 0)
                self.assertFalse(q.prop('busy'))
                q.pin('rst', 1)
                q.send(0x20 if is1677 else 0x04)
                self.assertFalse(q.prop('busy'))
                self.assertEqual(q.line, int(not is1677))
                q.advance(20000000)
                self.assertEqual(q.counters(), completed)
                q.pin('power', 1)
                self.assertEqual(q.pixels((0, 0), (0, 1)), [BLACK, BLACK])

                # Restart without rewriting RAM. Both planes reset to white.
                if is1677:
                    # Mode 2 holds equal bits, so the glass stays black until
                    # a full update drives the cleared BW plane.
                    q.send(refresh)
                    q.advance(10000000)
                    self.assertEqual(q.pixels((0, 0), (0, 1)), [BLACK, BLACK])
                    q.send(0x22, 0xf7)
                else:
                    q.send(refresh)
                    self.assertFalse(q.prop('busy'))  # booster is off
                    q.power_on()
                q.send(refresh)
                q.advance(10000000)
                self.assertEqual(q.pixels((0, 0), (0, 1)), [WHITE, WHITE])

                # An all-hold waveform would prevent the next black stroke.
                q.send(0x32 if is1677 else 0x20)
                q.spi(bytes(105) if is1677 else bytes([255]) * 535)
                q.send(0x22 if is1677 else 0x92)
                q.pin('power', 0)
                q.pin('power', 1)
                if not is1677:
                    q.power_on()
                q.send(write, 0)
                q.send(refresh)
                q.advance(10000000)
                self.assertEqual(q.pixels((0, 0)), [BLACK])

    def test_power_standby_sleep_and_reset(self):
        q = Panel(self, props=',pon-ms=3,pof-ms=4,busy-ms=5')

        def busy_for(ms):
            self.assertEqual(q.line, 0)
            q.advance(ms * 1000000 - 1)
            self.assertTrue(q.prop('busy'))
            q.advance(1)
            self.assertFalse(q.prop('busy'))
            self.assertEqual(q.line, 1)

        q.send(0x40)
        busy_for(2)
        self.assertEqual(q.spi(b'\0', read=True), 25)
        q.send(4)
        busy_for(3)
        q.send(0x10, 0)
        q.refresh(5000000)
        q.send(2, 0)
        busy_for(4)
        q.send(0x12)
        self.assertFalse(q.prop('busy'))
        q.send(4)
        busy_for(3)
        q.send(2, 0)
        busy_for(4)
        q.send(7, 0xa5)
        busy_for(1)
        q.send(4)
        self.assertFalse(q.prop('busy'))
        q.pin('rst', 0)
        self.assertEqual(q.line, 0)
        q.pin('rst', 1)
        busy_for(2)
        q.send(4)
        busy_for(3)
        q.send(0x10, 255)
        q.send(0x12)
        q.advance(4000000)
        q.reset()
        self.assertEqual(q.counters(), (1, 5000000))
        self.assertEqual(q.pixels((0, 0)), [BLACK])


if __name__ == '__main__':
    unittest.main()
