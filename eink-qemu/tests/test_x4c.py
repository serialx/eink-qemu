"""Xteink X4 Classic board wiring, exercised over QMP and qtest."""
from importlib import import_module
import subprocess
import unittest

boot = import_module('eink-qemu.tests.test_x4pro_boot')
GPIO = 0x60004000
RTC = 0x60008000
I2C = 0x60013000
PINS = dict(up=0, down=7, back=9, confirm=8, left=5, right=2, power=3)
BOOT_HOLD_NS = 2_500_000_000
KEY_MASK = sum(1 << pin for pin in PINS.values())


class Classic(boot.StockBootHarness):
    machine = 'x4c'

    def key(self, name, down):
        self.qmp('qom-set', path='/machine/x4c-keys', property=name, value=down)

    def pressed(self):
        return ~self.read(GPIO + 0x3c) & KEY_MASK

    def test_boot_hold(self):
        self.command(f'clock_step {BOOT_HOLD_NS - 1}')
        self.assertEqual(self.pressed(), 1 << 3)
        self.command('clock_step 1')
        self.assertEqual(self.pressed(), 0)

    def test_keys(self):
        self.command(f'clock_step {BOOT_HOLD_NS}')
        for name, pin in PINS.items():
            with self.subTest(key=name):
                self.key(name, True)
                self.assertEqual(self.pressed(), 1 << pin)
                self.assertEqual(self.read(GPIO + 0x38), 4)  # flash boot
                self.key(name, False)
                self.assertEqual(self.pressed(), 0)
        self.key('back', True)
        self.key('right', True)
        self.assertEqual(self.pressed(), (1 << 9) | (1 << 2))
        self.key('back', False)
        self.assertEqual(self.pressed(), 1 << 2)

    def test_keyboard(self):
        self.command(f'clock_step {BOOT_HOLD_NS}')
        for code, pin in [('esc', 9), ('backspace', 9), ('ret', 8),
                          ('left', 5), ('right', 2), ('up', 0), ('down', 7),
                          ('p', 3)]:
            with self.subTest(code=code):
                for down in (True, False):
                    data = dict(key=dict(type='qcode', data=code), down=down)
                    self.qmp('input-send-event', events=[dict(type='key', data=data)])
                    self.assertEqual(self.pressed(), (1 << pin) if down else 0)

    def test_charge_state(self):
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 21))

    def test_i2c_addresses(self):
        nack, complete = 1 << 10, 1 << 7
        devices = {0x51: 'bm8563', 0x63: 'cw2017', 0x6b: 'qmi8658'}
        for address in (*devices, 0x5d, 0x14, 0x6a):
            with self.subTest(address=hex(address)):
                self.write(I2C + 0x24, nack | complete)
                self.write(I2C + 0x1c, address << 1)
                self.write(I2C + 0x58, 6 << 11)  # START
                self.write(I2C + 0x5c, (1 << 11) | (1 << 8) | 1)  # checked WRITE
                self.write(I2C + 0x60, 2 << 11)  # STOP
                self.write(I2C + 4, 1 << 5)
                expected = complete if address in devices else complete | nack
                self.assertEqual(self.read(I2C + 0x20) & (nack | complete), expected)
                if address in devices:
                    path = '/machine/' + devices[address]
                    self.assertEqual(self.qmp('qom-get', path=path, property='address'),
                                     address)

    def sleep_on_key(self, pin, deep):
        self.write(RTC + 0x90, int(deep) << 31)
        self.write(RTC + 0xe0, (1 << 22) | (1 << pin))  # clear, select
        self.write(RTC + 0x64, 0)  # EXT1 all low
        self.write(RTC + 0x3c, 2 << 15)
        self.write(RTC + 0x18, 1 << 31)
        if deep:
            self.assertEqual(self.qmp('query-status')['status'], 'suspended')
        self.assertEqual(self.read(RTC + 0xe4), 0)

    def test_back_wake_after_power_tap(self):
        self.command(f'clock_step {BOOT_HOLD_NS}')
        self.key('power', True)
        self.command('clock_step 50000000')
        self.key('power', False)
        self.command('clock_step 300000000')
        self.sleep_on_key(PINS['back'], True)
        self.key('back', True)
        self.assertEqual(self.qmp('query-status')['status'], 'running')
        self.assertEqual(self.read(RTC + 0xe4), 1 << 9)
        self.assertEqual(self.pressed(), 1 << 9)
        self.key('back', False)
        self.assertEqual(self.pressed(), 0)

    def wake_by_key(self, deep):
        self.command(f'clock_step {BOOT_HOLD_NS}')
        for name, pin in PINS.items():
            with self.subTest(key=name):
                self.sleep_on_key(pin, deep)
                self.key(name, True)
                self.assertEqual(self.qmp('query-status')['status'], 'running')
                self.assertEqual(self.read(RTC + 0x38) & 63, 5 if deep else 1)
                self.assertEqual(self.read(RTC + 0x130), 2)
                self.assertEqual(self.read(RTC + 0xe4), 1 << pin)
                self.key(name, False)
                hold = deep and name == 'power'
                self.assertEqual(self.pressed(), 8 if hold else 0)
                self.command(f'clock_step {BOOT_HOLD_NS - 1}')
                self.assertEqual(self.pressed(), 8 if hold else 0)
                self.command('clock_step 1')
                self.assertEqual(self.pressed(), 0)

    def test_light_sleep(self):
        self.wake_by_key(False)

    def test_deep_sleep(self):
        self.wake_by_key(True)


class BootChord(boot.StockBootHarness):
    machine = 'x4c'
    extra_qemu_args = ['-global', 'x4c-keys.back=on']

    def test_preset_back(self):
        self.assertEqual(~self.read(GPIO + 0x3c) & KEY_MASK, (1 << 9) | (1 << 3))
        self.command(f'clock_step {BOOT_HOLD_NS}')
        self.assertEqual(~self.read(GPIO + 0x3c) & KEY_MASK, 1 << 9)


class Panel(boot.StockBootHarness):
    machine = 'x4c'
    model = 'uc8279-68'
    version = 0x000f680100

    def test_probe(self):
        panel = '/machine/peripheral/panel'
        self.assertEqual(self.qmp('qom-get', path=panel, property='type'), self.model)
        self.assertFalse(self.qmp('qom-get', path=panel, property='busy'))
        cs, dc, clk, sda = 1 << 13, 1 << 14, 1 << 12, 1 << 11
        self.write(GPIO + 4, cs | dc)
        self.write(GPIO + 0x20, cs | dc | clk | sda)
        self.assertEqual(bool(self.read(GPIO + 0x3c) & (1 << 18)),
                         self.model != 'ssd1677')
        self.write(GPIO + 12, cs | dc)
        for bit in range(7, -1, -1):
            self.write(GPIO + (8 if 0x70 & (1 << bit) else 12), sda)
            self.write(GPIO + 8, clk)
            self.write(GPIO + 12, clk)
        self.write(GPIO + 8, dc)
        self.write(GPIO + 0x28, sda)  # release MOSI
        value = 0
        for _ in range(40):
            self.write(GPIO + 8, clk)
            value = (value << 1) | bool(self.read(GPIO + 0x3c) & sda)
            self.write(GPIO + 12, clk)
        self.assertEqual(value, self.version)


class UC8179(Panel):
    machine = 'x4c,panel=uc8179'
    model = 'uc8179'
    version = 0x000001ffff


class UC8279(Panel):
    machine = 'x4c,panel=uc8279-68'


class SSD1677(Panel):
    machine = 'x4c,panel=ssd1677'
    model = 'ssd1677'
    version = 0xffffffffff


@unittest.skipUnless(boot.QEMU.exists(), 'build Xtensa QEMU first')
class InvalidPanel(unittest.TestCase):
    def test_invalid_panel(self):
        result = subprocess.run([boot.QEMU, '-M', 'x4c,panel=invalid', '-display', 'none'],
                                capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('X4 Classic panel must be', result.stderr)
