"""I2C protocol checks using the X4 Pro's S3 controller without firmware."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')


class SensorBus(boot.StockBootHarness):
    def transfer(self, address, data=(), count=0, nack=False):
        base = 0x60013000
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


class Touch(SensorBus):
    path = '/machine/gt911'

    def setUp(self):
        super().setUp()
        for line in ('power', 'rst'):
            self.command(f'set_irq_in {self.path} {line} 0 1')

    def test_track_id_and_point(self):
        self.qmp('qom-set', path=self.path, property='touch', value='333,678')
        self.assertEqual(self.transfer(0x5d, [0x81, 0x4e], 9),
                         bytes.fromhex('81 00 4d 01 a6 02 20 00 00'))


class StickyTouch(Touch):
    extra_qemu_args = ['-global', 'gt911.coords-at-byte0=on']

    def test_point_and_config(self):
        self.qmp('qom-set', path=self.path, property='touch', value='333,678')
        self.assertEqual(self.transfer(0x5d, [0x81, 0x50], 8),
                         bytes.fromhex('4d 01 a6 02 20 00 00 00'))
        self.assertEqual(self.transfer(0x5d, [0x81, 0x46], 4),
                         bytes.fromhex('e0 01 20 03'))
        self.transfer(0x5d, [0x81, 0, 1])
        self.assertEqual(self.transfer(0x5d, [0x81, 0], 1), bytes(1))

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
