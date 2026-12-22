"""A4 I2C peripherals on a bare ESP32-S3, without guest firmware."""
from importlib import import_module
import struct

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class I2CDevice(boot.StockBootHarness):
    machine = 'esp32s3'
    path = '/machine/peripheral/dut'

    def setUp(self):
        self.extra_qemu_args = [
            '-device', f'{self.device},id=dut,bus=i2c,address={self.address}']
        super().setUp()
        # Both controller buses are named i2c. Find the one qdev picked.
        self.base = {"/machine/soc/i2c0/i2c": 0x60013000,
                     "/machine/soc/i2c1/i2c": 0x60027000}[self.get_prop("parent_bus")]

    def set_prop(self, name, value):
        self.qmp('qom-set', path=self.path, property=name, value=value)

    def get_prop(self, name):
        return self.qmp('qom-get', path=self.path, property=name)

    def line(self, name, high):
        self.command(f'set_irq_in {self.path} {name} 0 {int(high)}')

    def advance(self, ms):
        self.command(f'clock_step {ms * 1000000}')

    def transfer(self, payload, count=0, nack=False):
        start, write, read, stop = 6 << 11, 1 << 11 | 256, 3 << 11, 2 << 11
        tx = [self.address << 1, *payload]
        cmds = [start, write | len(tx)]
        if count:
            tx.append(self.address << 1 | 1)
            cmds.extend([start, write | 1, read | count | 1024])
        self.assertLessEqual(max(len(tx), count), 32)
        self.write(self.base + 0x18, 0x3000)
        self.write(self.base + 0x18, 0)
        self.write(self.base + 0x24, 0xffffffff)
        for byte in tx:
            self.write(self.base + 0x1c, byte)
        for index, cmd in enumerate([*cmds, stop]):
            self.write(self.base + 0x58 + index * 4, cmd)
        self.write(self.base + 4, 1 << 5)
        self.assertEqual(self.read(self.base + 0x20), 0x480 if nack else 0x80)
        return bytes(self.read(self.base + 0x1c) for _ in range(count))

    def put(self, reg, *data):
        self.transfer([reg, *data])

    def get(self, reg, count=1):
        return self.transfer([reg], count)


class GSLX680(I2CDevice):
    device = 'gslx680,touch-map=five-point'
    address = 0x40

    def start(self):
        self.put(0xe0, 0x88)
        self.put(0xe4, 4)
        self.put(0xbc, 0, 0, 0, 0)
        self.put(0xf0, 2)
        self.put(0, 1, 2, 3, 4)
        self.put(0xe0, 0)
        self.assertEqual(self.get(0xb0, 4), b'ZZZZ')

    def test_upload_restart_and_reset(self):
        self.put(0xf0, 0x12)
        self.assertEqual(self.get(0xf0), b'\x12')
        self.assertEqual(self.get(0xfc, 4), bytes.fromhex('000082b4'))
        self.put(0xe0, 0x88)
        self.put(0x80, 3)
        self.put(0xe4, 4)
        self.put(3, 0x42)  # Partial word, not a firmware upload.
        self.put(0xe0, 0)
        self.set_prop('touch', '11,22')
        self.assertEqual(self.get(0x80, 8), bytes(8))
        self.assertEqual(self.get(0xb0, 8), bytes(8))
        self.put(0xe0, 0x88)
        # 139 synthetic pages of 32 words, using both page selector widths.
        for page in range(139):
            self.put(0xf0, *page.to_bytes(1 if page % 2 else 4, 'little'))
            for offset in range(0, 128, 16):
                self.put(offset, *((page + offset + i) & 255 for i in range(16)))
        for page in (0, 1, 138):
            self.put(0xf0, page)
            self.assertEqual(self.get(112, 16),
                             bytes((page + i) & 255 for i in range(112, 128)))
        self.put(0xe0, 0)
        self.assertEqual(self.get(0xb0, 4), b'ZZZZ')
        self.advance(60)
        self.assertEqual(int.from_bytes(self.get(0xb4, 4), 'little'), 6)
        self.assertEqual(self.get(0x80), b'\x01')
        self.put(0xe0, 0x88)
        self.advance(60)
        self.assertEqual(self.get(0x80, 8), bytes(8))
        self.put(0xe4, 4)
        self.put(0xbc, 0, 0, 0, 0)
        self.put(0xe0, 0)
        self.assertEqual(self.get(0xb0, 4), b'ZZZZ')
        self.line('rst', False)
        self.transfer([], nack=True)
        self.line('rst', True)
        self.put(0xe0, 0)
        self.assertEqual(self.get(0xb0, 8), bytes(8))
        self.assertEqual(self.get(0x80, 8), bytes(8))

    def point(self):
        count, ry, rx = struct.unpack('<IHH', self.get(0x80, 8))
        self.assertEqual(count, 1)
        self.assertLess(ry, 681)
        self.assertEqual(rx >> 12, 0)
        self.assertLess(rx, 920)
        return rx, ry

    def test_factory_calibration(self):
        self.start()
        # Inverse fan clips at the glass: (0,0) raw maps back to (16,752).
        points = {(80, 168): (720, 94), (472, 168): (694, 560),
                  (472, 444): (392, 558), (80, 444): (374, 97),
                  (276, 306): (549, 337), (0, 0): (919, 0),
                  (551, 0): (919, 680), (551, 767): (0, 680),
                  (0, 767): (0, 0)}
        for pixel, raw in points.items():
            self.set_prop('touch', '%d,%d' % pixel)
            self.assertEqual(self.point(), raw, pixel)
        self.set_prop('touch', 'up')
        self.assertEqual(self.get(0x80, 24), bytes(24))

    def test_home_and_tap(self):
        self.start()
        key = bytes.fromhex('01000000 2010a003')
        self.set_prop('home', True)
        self.advance(800)
        self.assertEqual(self.get(0x80, 8), key)
        self.set_prop('home', False)
        self.assertEqual(self.get(0x80, 8), bytes(8))
        self.set_prop('tap', 'home')
        self.advance(99)
        self.assertEqual(self.get(0x80, 8), key)
        self.advance(1)
        self.assertFalse(self.get_prop('home'))
        self.set_prop('tap', '276,306')
        self.assertEqual(self.point(), (549, 337))
        self.advance(100)
        self.assertEqual(self.get(0x80, 8), bytes(8))

    def test_host_click(self):
        self.start()

        def button(down):
            self.qmp('input-send-event', events=[
                dict(type='btn', data=dict(button='left', down=down))])

        button(True)
        button(False)
        self.advance(99)
        self.assertEqual(self.point(), (919, 0))
        self.advance(1)
        self.assertEqual(self.get(0x80, 8), bytes(8))

    def test_batched_pointer_and_hover(self):
        self.start()

        def move(axis, value):
            return dict(type='abs', data=dict(axis=axis, value=value))

        def click(button):
            return [dict(type='btn', data=dict(button=button, down=state))
                    for state in (True, False)]

        self.qmp('input-send-event', events=[
            move('x', 32767), move('y', 32767), *click('left')])
        self.qmp('input-send-event', events=[move('x', 0), move('y', 0)])
        self.assertEqual(self.point(), (0, 680))
        self.advance(100)
        self.assertEqual(self.get(0x80), b'\0')
        self.qmp('input-send-event', events=click('right'))
        self.advance(99)
        self.assertEqual(self.get(0x84, 4), bytes.fromhex('2010a003'))
        self.advance(1)
        self.assertEqual(self.get(0x80), b'\0')

    def test_interrupts(self):
        self.start()
        self.command(f'irq_intercept_out {self.path} int')

        def pulse():
            self.proc.stdin.write('clock_step 1000000\n')
            self.proc.stdin.flush()
            for edge in ('raise', 'lower'):
                self.assertEqual(self.proc.stdout.readline().strip(),
                                 f'IRQ {edge} 0')
            self.assertTrue(self.proc.stdout.readline().startswith('OK'))

        self.set_prop('touch', '100,100')
        pulse()
        self.set_prop('touch', 'up')
        pulse()
        self.advance(20)


class GSLFitted(I2CDevice):
    device = 'gslx680'
    address = 0x40

    def test_hardware_fit(self):
        GSLX680.start(self)
        self.assertEqual(self.get_prop('touch-map'), 'fitted')
        for x, y in [(23, 29), (528, 26), (25, 739), (526, 737), (276, 384),
                     (0, 767), (551, 767), (0, 0), (551, 0)]:
            self.set_prop('touch', f'{x},{y}')
            rx, ry = GSLX680.point(self)
            self.assertNotEqual((rx, ry), (0, 0))
            # The measured digitizer crop misses two left and twelve bottom pixels.
            px = 551 - max(0, 551 - ry * 551 // 680 - 28) * 551 / 525
            py = max(0, (920 - rx) * 767 // 920 - 12)
            self.assertAlmostEqual(px, max(2, x), delta=1)
            self.assertEqual(py, min(755, y))


class GSLLinear(I2CDevice):
    device = 'gslx680,touch-map=linear'
    address = 0x40

    def test_linear_calibration(self):
        GSLX680.start(self)
        for x, y in [(0, 0), (551, 0), (551, 767), (0, 767), (276, 384)]:
            self.set_prop('touch', f'{x},{y}')
            rx, ry = GSLX680.point(self)
            self.assertEqual((ry * 551 // 680, (920 - rx) * 767 // 920), (x, y))


class CW2015(I2CDevice):
    device = 'cw2015'
    address = 0x62

    def test_profile_mismatch_upload_and_por(self):
        def profile():
            return b''.join(self.get(reg, 8) for reg in range(0x10, 0x50, 8))

        self.assertEqual(self.get(0), b'\x73')
        resident = profile()
        self.assertGreater(len(set(resident)), 16)
        target = bytes(range(64))
        self.assertNotEqual(resident, target)
        # CrossPoint compares in eight-byte reads and rewrites byte by byte.
        config = self.get(8)[0]
        mode = self.get(10)[0]
        for i, value in enumerate(target):
            self.put(0x10 + i, value)
        self.put(8, config | 2)
        self.put(10, mode | 15)
        self.advance(20)
        self.assertEqual(self.get(2, 6), bytes(6))
        self.put(10, mode & 0xf0)
        self.assertEqual(profile(), target)
        self.assertTrue(self.get(8)[0] & 2)
        self.assertEqual(self.get(4)[0], self.get_prop('soc'))
        self.qmp('system_reset')
        self.assertEqual(profile(), target)

    def test_measurements_sleep_and_quick_start(self):
        self.set_prop('voltage-mv', 3876)
        self.set_prop('soc', 72)
        sample = self.get(2, 6)
        vcell, soc, minutes = struct.unpack('>HHH', sample)
        self.assertEqual((vcell * 305 + 500) // 1000, 3876)
        self.assertEqual(soc, 72 * 256)
        self.assertGreater(minutes, 0)
        self.assertLess(minutes, 8192)
        self.put(10, 0xc0)
        self.set_prop('soc', 56)
        self.set_prop('voltage-mv', 3740)
        self.assertEqual(self.get(10), b'\xc0')
        self.assertEqual(self.get(2, 6), sample)
        self.put(10, 0x30)
        self.assertEqual(self.get(10), b'\0')
        self.assertEqual(self.get(4, 2), bytes([56, 0]))
        self.assertLess(int.from_bytes(self.get(2, 2), 'big'), vcell)
        self.put(4, 100)
        self.assertEqual(self.get(4)[0], 56)

    def test_low_charge_alert(self):
        self.put(8, 10 << 3 | 2)
        self.set_prop('soc', 10)
        self.assertTrue(self.get(6)[0] & 128)
        self.put(6, 0)
        self.assertFalse(self.get(6)[0] & 128)
        self.set_prop('soc', 12)
        self.assertFalse(self.get(6)[0] & 128)
        self.set_prop('soc', 9)
        self.assertTrue(self.get(6)[0] & 128)


class LM3630A(I2CDevice):
    device = 'lm3630a'
    address = 0x36

    def check_defaults(self):
        self.assertEqual(self.get(0, 16),
                         bytes.fromhex('c01838 0000 1f1f') + bytes(9))
        self.assertEqual(self.get(0x1f), b'\x02')
        self.assertEqual(self.get(0x50), b'\0')

    def test_enable_and_reset(self):
        self.transfer([], nack=True)
        self.line('enable', True)
        self.check_defaults()
        self.put(0x1f, 0)
        self.assertEqual(self.get(0x1f), b'\x02')
        self.put(0x50, 3)
        self.assertEqual(self.get(0x50), b'\x03')
        self.put(0x0f, 1)
        self.check_defaults()
        self.put(0, 6)
        self.put(3, 42, 87)
        self.line('enable', False)
        self.transfer([], nack=True)
        self.assertFalse(self.get_prop('bank-a-on'))
        self.assertFalse(self.get_prop('bank-b-on'))
        self.line('enable', True)
        self.check_defaults()

    def test_banks_and_sleep(self):
        self.line('enable', True)
        self.put(0x50, 3)
        self.put(1, 0x18, 0x38)
        self.put(5, 16, 16)
        self.put(3, 50, 150)
        self.assertEqual(self.get(3, 2), bytes(2))
        self.put(0, self.get(0)[0] & ~0x80)
        self.assertEqual(self.get(0)[0], 0)
        self.put(3, 50, 150)
        self.assertEqual(self.get(3, 4), bytes([50, 150, 16, 16]))
        self.assertEqual(self.get_prop('bank-a'), 50)
        self.assertEqual(self.get_prop('bank-b'), 150)
        for ctrl, a, b in [(0, False, False), (4, True, False),
                           (2, False, True), (6, True, True),
                           (7, True, False), (0x86, False, False)]:
            self.put(0, ctrl)
            self.assertEqual(self.get_prop('bank-a-on'), a)
            self.assertEqual(self.get_prop('bank-b-on'), b)
        self.assertEqual(self.get(0)[0], 0xc6)
        self.put(3, 0, 0)
        self.assertEqual(self.get(3, 2), bytes([50, 150]))
