"""Xteink X4 Classic board wiring, exercised over QMP and qtest."""
from importlib import import_module
from pathlib import Path
import subprocess
import unittest

boot = import_module('eink-qemu.tests.test_x4pro_boot')
GPIO = 0x60004000
SPI2 = 0x60024000
CS, DC, CLK, SDA, RST, BUSY = (1 << pin for pin in (13, 14, 12, 11, 10, 18))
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

    def setUp(self):
        super().setUp()
        self.write(GPIO + 4, CS | DC | RST)
        self.write(GPIO + 0x20, CS | DC | RST | CLK)
        self.write(GPIO + 12, CS | DC)

    def prop(self, name):
        return self.qmp('qom-get', path='/machine/peripheral/panel', property=name)

    def check_busy(self, active):
        self.assertEqual(self.prop('busy'), active)
        level = active if self.model == 'ssd1677' else not active
        self.assertEqual(bool(self.read(GPIO + 0x3c) & BUSY), level)

    def gpio_command(self, command):
        self.write(GPIO + 0x24, SDA)
        for bit in range(7, -1, -1):
            self.write(GPIO + (8 if command & (1 << bit) else 12), SDA)
            self.write(GPIO + 8, CLK)
            self.write(GPIO + 12, CLK)
        self.write(GPIO + 8, DC)
        self.write(GPIO + 0x28, SDA)  # release MOSI

    def gpio_read(self, command, size):
        self.gpio_command(command)
        value = 0
        for _ in range(size * 8):
            self.write(GPIO + 8, CLK)
            value = (value << 1) | bool(self.read(GPIO + 0x3c) & SDA)
            self.write(GPIO + 12, CLK)
        return value

    def test_probe(self):
        self.assertEqual(self.prop('type'), self.model)
        self.check_busy(False)
        self.assertEqual(self.gpio_read(0x70, 5), self.version)

    def spi(self, value, size=1, read=False):
        self.write(SPI2 + 0x0c, 39 << 12)  # 80 MHz / 40
        self.write(SPI2 + 0x10, (1 << 17) | (1 << (28 if read else 27)))  # SIO
        self.write(SPI2 + 0x98, value)
        self.write(SPI2 + 0x1c, size * 8 - 1)
        self.write(SPI2, 1 << 24)  # CMD.USR
        # 4 us per byte, two extra clocks and 650 ns transaction overhead.
        self.command(f'clock_step {4000 * size + 1649}')
        self.assertTrue(self.read(SPI2) & (1 << 24))
        self.command('clock_step 1')
        self.assertFalse(self.read(SPI2) & (1 << 24))
        if read:
            return self.read(SPI2 + 0x98).to_bytes(4, 'little')[:size]

    def test_gpspi2_probe(self):
        self.spi(0x70)
        self.write(GPIO + 8, DC)
        self.assertEqual(self.spi(0, 3, read=True), self.version.to_bytes(5, 'big')[:3])

    def test_reset(self):
        if self.model == 'ssd1677':
            self.gpio_command(0x12)  # SWRESET
            self.check_busy(True)
            self.command('clock_step 1999999')
            self.check_busy(True)
            self.command('clock_step 1')
        else:
            self.spi(0x12)  # DRF
            self.check_busy(True)
            self.write(GPIO + 12, RST)
            self.check_busy(False)
            self.write(GPIO + 8, RST)
            self.command('clock_step 3000000000')
        self.check_busy(False)
        self.assertEqual(self.prop('refreshes'), 0)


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

    def test_gpio_id(self):
        # Unlike 0x70, this read distinguishes a driven bus from a pull-up.
        self.assertEqual(self.gpio_read(0x2e, 5), 0xcafe001677)

    def send(self, command, data=()):
        self.write(GPIO + 12, DC)
        self.spi(command)
        self.write(GPIO + 8, DC)
        for i in range(0, len(data), 4):
            chunk = data[i:i + 4]
            self.spi(int.from_bytes(chunk, 'little'), len(chunk))

    def test_text_page_turn(self):
        # CrossPoint one-pass text LUT. Code 1 holds the existing ink.
        lut = bytearray(105)  # the five voltage bytes use separate registers
        lut[0:2] = (0x15, 0x54)
        lut[20:22] = (0xa9, 0x40)
        lut[30:32] = (0x0a, 0xaa)
        lut[50:60] = (3, 1, 2, 2, 0, 2, 8, 2, 8, 0)
        lut[100:] = (0x33,) * 5
        self.send(0x12)
        self.command('clock_step 3000000')
        self.send(0x44, (0, 0, 7, 0))  # one byte per plane
        self.send(0x45, (0, 0, 0, 0))
        self.send(0x32, lut)
        self.send(0x22, (0xcc,))  # display without loading OTP

        def page(bw, red):
            self.send(0x24, (bw,))
            self.send(0x26, (red,))
            self.send(0x20)
            self.command('clock_step 500000000')
            shot = Path(self.directory.name) / 'page.ppm'
            self.qmp('screendump', filename=str(shot), format='ppm', device='panel')
            pixels = shot.read_bytes().split(b'\n', 3)[3]
            # RAM row zero runs down the left edge in portrait mode.
            return [pixels[y * 480 * 3] for y in range(4)]

        first = page(0x4f, 0x6f)   # 0 3 2 0
        second = page(0x9f, 0xaf)  # 3 0 2 1
        black, white, gray, held = first
        self.assertLess(black, gray)
        self.assertLess(gray, white)
        self.assertEqual(held, black)
        self.assertEqual(second, [white, black, gray, black])


@unittest.skipUnless(boot.QEMU.exists(), 'build Xtensa QEMU first')
class InvalidPanel(unittest.TestCase):
    def test_invalid_panel(self):
        result = subprocess.run([boot.QEMU, '-M', 'x4c,panel=invalid', '-display', 'none'],
                                capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('X4 Classic panel must be', result.stderr)
