"""I2C protocol checks using the X4 Pro's S3 controller without firmware."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class SensorBus(boot.StockBootHarness):
    base = 0x60027000

    def transfer(self, address, data=(), count=0, nack=False):
        base = self.base
        self.write(base + 0x24, 0xffff)
        self.write(base + 0x18, 3 << 12)
        self.write(base + 0x18, 0)
        start, write, read, stop = 6 << 11, (1 << 11) | 256, 3 << 11, 2 << 11
        ops = []
        if data or not count:
            self.write(base + 0x1c, address << 1)
            for byte in data:
                self.write(base + 0x1c, byte)
            ops.extend((start, write | (1 + len(data))))
        if count:
            self.write(base + 0x1c, (address << 1) | 1)
            ops.extend((start, write | 1, read | 1024 | count))
        for i, op in enumerate(ops + [stop]):
            self.write(base + 0x58 + 4 * i, op)
        self.write(base + 4, 1 << 5)
        self.assertEqual(bool(self.read(base + 0x20) & 1024), nack, hex(address))
        if not nack:
            return bytes(self.read(base + 0x1c) for _ in range(count))


class StickyBus(SensorBus):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_sensor_wiring(self):
        self.assertEqual(self.transfer(0x6a, [0x0f], 1), b'\x6a')
        self.transfer(0x44, [0x89])
        self.assertEqual(self.transfer(0x44, count=6)[:2], b'SH')


class Touch(SensorBus):
    base = 0x60013000
    path = '/machine/gt911'
    status_after_clear = 0x81  # The X4 Pro repeats a held point immediately.

    def setUp(self):
        super().setUp()
        for line in ('power', 'rst'):
            self.command(f'set_irq_in {self.path} {line} 0 1')

    def test_track_id_and_point(self):
        self.qmp('qom-set', path=self.path, property='touch', value='333,678')
        self.assertEqual(self.transfer(0x5d, [0x81, 0x4e], 9),
                         bytes.fromhex('81 00 4d 01 a6 02 20 00 00'))
        self.transfer(0x5d, [0x81, 0x4e, 0])
        self.assertEqual(self.transfer(0x5d, [0x81, 0x4e], 1)[0],
                         self.status_after_clear)


class StickyTouch(Touch):
    extra_qemu_args = ['-global', 'gt911.coords-at-byte0=on']
    status_after_clear = 0

    def test_point_and_config(self):
        self.qmp('qom-set', path=self.path, property='touch', value='333,678')
        self.assertEqual(self.transfer(0x5d, [0x81, 0x50], 8),
                         bytes.fromhex('4d 01 a6 02 20 00 00 00'))
        self.assertEqual(self.transfer(0x5d, [0x81, 0x46], 4),
                         bytes.fromhex('e0 01 20 03'))
        self.transfer(0x5d, [0x80, 0x48, 0xc0, 3, 0x40, 6])
        self.transfer(0x5d, [0x81, 0, 1])
        self.assertEqual(self.transfer(0x5d, [0x81, 0], 1), bytes(1))

        self.transfer(0x5d, [0x81, 0x4e, 0])
        self.command('clock_step 10000000')
        self.assertEqual(self.transfer(0x5d, [0x81, 0x50], 4),
                         bytes.fromhex('9a 02 4c 05'))
        self.command(f'set_irq_in {self.path} power 0 0')
        self.transfer(0x5d, nack=True)
        self.command(f'set_irq_in {self.path} power 0 1')
        self.assertEqual(self.transfer(0x5d, [0x81, 0x50], 4),
                         bytes.fromhex('4d 01 a6 02'))

    def test_reset_sleep_and_doze(self):
        def wire(name, level):
            self.command(f'set_irq_in {self.path} {name} 0 {level}')

        wire('rst', 0)
        wire('int-in', 1)
        wire('rst', 1)
        wire('int-in', 0)
        self.transfer(0x5d, nack=True)
        self.transfer(0x14, [0x80, 0x40, 5])
        self.transfer(0x14, nack=True)
        wire('int-in', 1)
        self.transfer(0x14, [0x80, 0x40, 8])
        self.assertEqual(self.transfer(0x14, [0x81, 0x40], 4), b'GEST')
        for point in ('12,45', 'up', '12,45'):
            self.qmp('qom-set', path=self.path, property='touch', value=point)
        self.assertEqual(self.transfer(0x14, [0x81, 0x4b], 1), b'\xcc')
        self.transfer(0x14, [0x80, 0x40, 0])
        self.assertEqual(self.transfer(0x14, [0x81, 0x40], 4), b'911\0')


class Gauge(SensorBus):
    extra_qemu_args = ['-device', 'bq27220,address=0x55,design-cap-mah=750']

    def word(self, reg):
        return int.from_bytes(self.transfer(0x55, [reg], 2), 'little')

    def send(self, reg, value):
        self.transfer(0x55, [reg, value & 255, value >> 8])

    def test_controls(self):
        self.send(0, 1)
        self.assertEqual(self.word(0), 0xffa5)
        self.assertEqual(self.word(0), 0)
        self.assertEqual(self.word(0x40), 0x220)
        self.send(0x3e, 2)
        self.assertEqual(self.word(0x3e), 2)
        self.assertEqual(self.word(0x40), 0x220)
        self.assertEqual(self.word(0x60) >> 8, 15)
        self.send(0, 3)
        self.assertNotEqual(self.word(0x40), 0)
        self.send(0, 0x13)
        self.assertEqual(self.word(0) & 8, 8)
        self.send(0, 0x14)
        self.assertEqual(self.word(0) & 8, 0)

    def test_profile(self):
        def program(addr, value, checksum_error=0, length=6):
            data = addr.to_bytes(2, 'little') + value.to_bytes(2, 'big')
            self.transfer(0x55, b'\x3e' + data)
            self.transfer(0x55, [0x60, (~sum(data) & 255) ^ checksum_error, length])

        self.assertEqual(self.word(0x3c), 750)
        self.assertEqual(self.word(0x12), 750)
        self.assertEqual(self.word(0x10), 600)
        self.send(0, 0x90)
        self.assertEqual(self.word(0x3a) & 0x406, 6)
        self.send(0, 0x0414)
        self.send(0, 0x3672)
        self.assertEqual(self.word(0x3a) & 6, 4)
        program(0x929f, 725)
        self.assertEqual(self.word(0x3c), 750)
        self.send(0, 0x90)
        self.assertEqual(self.word(0x3a) & 0x406, 0x404)
        program(0x929f, 725, checksum_error=1)
        program(0x929f, 725, length=3)
        self.assertEqual(self.word(0x3c), 750)
        program(0x929f, 725)
        program(0x92a7, 0x1234)
        self.send(0, 0x91)
        self.assertEqual(self.word(0x3c), 725)
        self.send(0x3e, 0x92a7)
        self.assertEqual(self.word(0x40), 0x3412)
        self.send(0, 0xffff)
        self.send(0, 0xffff)
        self.send(0, 0x90)
        self.assertEqual(self.word(0x3a) & 0x406, 0x402)
        self.send(0x3e, 0x929d)
        old = self.transfer(0x55, [0x40], 2)
        checksum, length = self.transfer(0x55, [0x60], 2)
        new = (700).to_bytes(2, 'big')
        self.transfer(0x55, b'\x40' + new)
        self.transfer(0x55, [0x60, (checksum + sum(old) - sum(new)) & 255, length])
        self.send(0, 0x92)
        self.send(0, 0x30)
        self.assertEqual(self.word(0x3a) & 0x406, 6)
        self.assertEqual(self.word(0x12), 700)
        self.assertEqual(self.word(0x10), 560)


class Environment(SensorBus):
    extra_qemu_args = ['-device', 'sht4x,address=0x44,id=climate']

    def sample(self):
        data = self.transfer(0x44, count=6)
        for i in (0, 3):
            crc = 255
            for byte in data[i:i + 3]:
                crc ^= byte
                for _ in range(8):
                    crc = ((crc << 1) & 255) ^ (0x31 if crc & 128 else 0)
            self.assertEqual(crc, 0)
        return int.from_bytes(data[:2], 'big'), int.from_bytes(data[3:5], 'big')

    def test_measurement(self):
        for cmd, us in [(0xfd, 6900), (0xf6, 3700), (0xe0, 1300),
                        (0x39, 1000000), (0x2f, 1000000), (0x1e, 1000000),
                        (0x32, 100000), (0x24, 100000), (0x15, 100000)]:
            with self.subTest(cmd=cmd):
                self.transfer(0x44, [cmd])
                self.command(f'clock_step {us * 1000 - 1}')
                self.transfer(0x44, count=6, nack=True)
                self.transfer(0x44, [0xfd], nack=True)
                self.command('clock_step 1')
                temp, rh = self.sample()
                self.assertAlmostEqual(175 * temp / 65535 - 45, 23, places=2)
                self.assertAlmostEqual(125 * rh / 65535 - 6, 45, places=2)
                self.transfer(0x44, count=6, nack=True)

    def test_serial_reset_and_environment(self):
        self.transfer(0x44, [0x89])
        self.assertEqual(self.sample(), (0x5348, 0x5440))
        self.transfer(0x44, [0x89])
        self.transfer(0x44, [0x94])
        self.transfer(0x44, nack=True)
        self.command('clock_step 1000000')
        self.transfer(0x44, count=6, nack=True)
        for name, value in [('temperature-mc', -5500), ('humidity-mpct', 98700)]:
            self.qmp('qom-set', path='/machine/peripheral/climate',
                     property=name, value=value)
        self.transfer(0x44, [0xfd])
        self.command('clock_step 10000000')
        temp, rh = self.sample()
        self.assertAlmostEqual(175 * temp / 65535 - 45, -5.5, places=2)
        self.assertAlmostEqual(125 * rh / 65535 - 6, 98.7, places=2)


class Motion(SensorBus):
    extra_qemu_args = ['-device', 'lsm6ds3,address=0x6a,id=motion']

    def axis(self, name, value):
        self.qmp('qom-set', path='/machine/peripheral/motion',
                 property=name, value=value)

    def reg(self, reg, n=1):
        return self.transfer(0x6a, [reg], n)

    def test_seeed_rotation(self):
        self.assertEqual(self.reg(0x0f), b'\x6a')
        self.assertEqual(self.reg(0x12), b'\x04')
        self.assertEqual(self.reg(0x1e), b'\x00')
        self.transfer(0x6a, [0x10, 0x4a, 0x40, 0x44])
        self.assertEqual(self.reg(0x1e), b'\x07')
        self.assertEqual(self.reg(0x20, 14), bytes(10) + bytes.fromhex('fb df 00 00'))
        self.assertEqual(self.reg(0x1e), b'\x00')
        self.command('clock_step 10000000')
        self.assertEqual(self.reg(0x1e), b'\x03')
        for x, y in [(-1000, 0), (0, 1000), (1000, 0)]:
            self.axis('accel-x-mg', x)
            self.axis('accel-y-mg', y)
            self.command('clock_step 10000000')
            data = self.reg(0x28, 6)
            for i, mg in enumerate((x, y, 0)):
                raw = int.from_bytes(data[2*i:2*i+2], 'little', signed=True)
                self.assertAlmostEqual(raw * 0.122, mg, delta=0.062)

    def test_freeink_ranges_and_bdu(self):
        self.axis('gyro-x-mdps', 280000)
        self.axis('gyro-y-mdps', -87500)
        self.transfer(0x6a, [0x10, 0x40, 0x40, 0x44])
        self.assertEqual(self.reg(0x22, 6), bytes.fromhex('00 7d f0 d8 00 00'))
        low = self.reg(0x2a)
        self.axis('accel-y-mg', 1000)
        self.command('clock_step 10000000')
        self.assertEqual(low + self.reg(0x2b), (-16393).to_bytes(2, 'little', signed=True))
        self.command('clock_step 10000000')
        for fs, value in enumerate((16393, 2049, 8197, 4098)):
            self.transfer(0x6a, [0x10, 0x40 | fs << 2])
            self.assertEqual(self.reg(0x2a, 2), value.to_bytes(2, 'little'))
        for fs, value in [(2, 32767), (0, 32000), (4, 16000), (8, 8000), (12, 4000)]:
            self.transfer(0x6a, [0x11, 0x40 | fs])
            self.assertEqual(self.reg(0x22, 2), value.to_bytes(2, 'little'))

    def test_configuration_and_reset(self):
        self.transfer(0x6a, [0x5b, 0x22, 0x33, 0x44, 0x55])
        self.assertEqual(self.reg(0x5b, 4), bytes.fromhex('22 33 44 55'))
        self.assertEqual(self.reg(0x3a, 2), b'\x00\x10')
        self.transfer(0x6a, [0x12, 0])
        self.assertEqual(self.reg(0x0f, 2), b'\x6a\x6a')
        self.transfer(0x6a, [0x12, 1])
        self.assertEqual(self.reg(0x12), b'\x04')
        self.assertEqual(self.reg(0x5b, 4), bytes(4))


class X3Gauge(import_module('eink-qemu.tests.test_x4_boot').C3PanelFixture):
    machine = 'x3'
    base = 0x60013000
    transfer = SensorBus.transfer
    word = Gauge.word
    send = Gauge.send

    def test_legacy_word_access(self):
        self.assertEqual(self.word(0x3a), 6)
        self.assertEqual(self.word(0x3c), 650)
        self.assertEqual(self.word(0x12), 650)
        self.assertEqual(self.word(0x10), 520)
        self.assertEqual(self.word(0x0c), 0xffb0)
        self.assertEqual(self.word(0x08), 3900)
        self.assertEqual(self.word(0x2c), 80)
        for sub in (0x0414, 0x3672, 0xffff, 0xffff, 0x90):
            self.send(0, sub)
        self.assertEqual(self.word(0x3a), 0x402)
        self.send(0x3e, 0x929f)
        self.assertEqual(self.word(0x40), 0x8a02)
        self.assertEqual(self.word(0x60) >> 8, 6)
        self.send(0x40, 0xbc02)
        self.send(0x60, 0x0600 | (~(0x9f + 0x92 + 2 + 0xbc) & 255))
        self.send(0, 0x91)
        self.send(0, 0x30)
        self.assertEqual(self.word(0x3a), 6)
        self.assertEqual(self.word(0x3c), 700)


class StickyGauge(SensorBus):
    machine = 'sticky'
    flash_size = 32 << 20
    send = Gauge.send
    word = Gauge.word

    def test_in_use_profile(self):
        def read_dm(address, size=2):
            self.send(0x3e, address)
            return int.from_bytes(self.transfer(0x55, [0x40], size), 'big')

        self.assertEqual(self.word(0x2c), 80)
        self.assertEqual(self.word(0x10), 600)
        self.assertEqual(self.word(0x12), 750)
        self.send(0, 0x0414)
        self.send(0, 0x3672)
        self.assertEqual(read_dm(0x928d, 1), 99)
        for address, value in ((0x9201, 600), (0x92a5, 100), (0x92b4, 2999),
                               (0x92b7, 3340), (0x92ba, 3409)):
            self.assertEqual(read_dm(address), value, hex(address))

        # The gauge stays on battery power even if the ESP32 resets.
        self.send(0, 0x90)
        data = bytes.fromhex('01 92 02 59')
        self.transfer(0x55, b'\x3e' + data)
        self.transfer(0x55, [0x60, ~sum(data) & 255, 6])
        self.send(0, 0x91)
        self.qmp('system_reset')
        self.send(0, 0x0414)
        self.send(0, 0x3672)
        self.assertEqual(read_dm(0x9201), 601)
        self.assertEqual(self.word(0x2c), 80)

    def test_charge_current(self):
        def current():
            data = self.transfer(0x55, [0x0c], 2)
            return int.from_bytes(data, 'little', signed=True)

        self.write(0x6000402c, 1 << 7)  # GPIO39, active-low charger enable
        self.assertLess(current(), 0)
        self.qmp('qom-set', path='/machine', property='external-power', value=True)
        self.assertGreater(current(), 0)
        self.write(0x60004014, 1 << 7)
        self.assertLess(current(), 0)
        self.write(0x60004018, 1 << 7)
        self.assertGreater(current(), 0)
        self.qmp('qom-set', path='/machine', property='external-power', value=False)
        self.assertLess(current(), 0)


class StickyDigitizer(SensorBus):
    machine = 'sticky'
    flash_size = 32 << 20
    base = 0x60013000

    def test_held_contact_scan(self):
        path = '/machine/gt911'
        for line in ('power', 'rst'):
            self.command(f'set_irq_in {path} {line} 0 1')

        def touch(value):
            self.qmp('qom-set', path=path, property='touch', value=value)

        def status():
            return self.transfer(0x5d, [0x81, 0x4e], 1)[0]

        def clear():
            self.transfer(0x5d, [0x81, 0x4e, 0])

        touch('240,750')
        self.assertEqual(status(), 0x81)
        clear()
        self.assertEqual(status(), 0)
        self.command('clock_step 9000000')
        touch('241,749')
        self.assertEqual(status(), 0)
        self.command('clock_step 1000000')
        self.assertEqual(status(), 0x81)
        self.assertEqual(self.transfer(0x5d, [0x81, 0x50], 4),
                         bytes.fromhex('f1 00 32 00'))
        clear()
        self.command('clock_step 10000000')
        self.assertEqual(status(), 0x81)
        touch('up')
        self.assertEqual(status(), 0x81)  # Preserve the unread contact.
        clear()
        self.assertEqual(status(), 0x80)
        clear()
        self.command('clock_step 20000000')
        self.assertEqual(status(), 0)

    def test_portrait_corners(self):
        path = '/machine/gt911'
        for line in ('power', 'rst'):
            self.command(f'set_irq_in {path} {line} 0 1')
        for x, y in [(0, 0), (479, 0), (0, 799), (479, 799), (240, 400)]:
            self.qmp('qom-set', path=path, property='touch', value=f'{x},{y}')
            self.assertEqual(self.transfer(0x5d, [0x81, 0x50], 4),
                             x.to_bytes(2, 'little') + (799 - y).to_bytes(2, 'little'))
            self.qmp('qom-set', path=path, property='touch', value='up')
            for _ in range(2):  # acknowledge contact then release
                self.transfer(0x5d, [0x81, 0x4e, 0])
