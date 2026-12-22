"""A4 pad routing, SPI framing and power checks without guest firmware."""
import importlib
import tempfile

boot = importlib.import_module('eink-qemu.tests.test_x4pro_boot')

GPIO, MUX = 0x60004000, 0x60009000
SPI2, SPI3 = 0x60024000, 0x60025000
OUT, IN = GPIO + 0x554, GPIO + 0x154
KEEP = 1 << 30
DUPLEX = (3 << 27) | 1


class EegoA4(boot.StockBootHarness):
    machine = 'eego_a4'

    def setUp(self):
        disk = tempfile.NamedTemporaryFile()
        self.addCleanup(disk.close)
        disk.truncate(64 << 20)
        self.extra_qemu_args = ['-drive', f'file={disk.name},if=sd,format=raw']
        super().setUp()

    def pin(self, n):
        return (self.read(GPIO + 0x3c + 4 * (n // 32)) >> (n % 32)) & 1

    def test_default_console_is_portrait_panel(self):
        with tempfile.NamedTemporaryFile() as image:
            self.qmp('screendump', filename=image.name)
            self.assertEqual(image.readline(), b'P6\n')
            self.assertEqual(image.readline(), b'552 768\n')

    def transfer(self, base, data, user=DUPLEX):
        self.write(base + 0x10, user)
        self.write(base + 0x1c, len(data) * 8 - 1)
        self.write(base + 0x98, int.from_bytes(data, 'little'))
        self.write(base, 1 << 24)
        self.command('clock_step 100000')
        return self.read(base + 0x98).to_bytes(4, 'little')[:len(data)]

    def test_cs_polarity_disable_keep_and_direct(self):
        self.write(MUX + 4 * 11, 4 << 12)  # direct FSPICS0
        self.write(OUT + 4 * 21, 111)
        self.write(SPI2 + 0x20, KEEP | 0x3c | (2 << 7))
        self.assertEqual((self.pin(10), self.pin(21)), (1, 0))
        self.write(SPI2 + 0x10, DUPLEX)
        self.write(SPI2 + 0x1c, 7)
        self.write(SPI2, 1 << 24)
        self.assertEqual((self.pin(10), self.pin(21)), (0, 1))
        self.command('clock_step 100000')
        self.assertEqual((self.pin(10), self.pin(21)), (0, 1))
        self.write(SPI2 + 0x20, 0x3d | (2 << 7))
        self.assertEqual((self.pin(10), self.pin(21)), (1, 0))
        self.write(SPI2, 1 << 24)
        self.assertEqual((self.pin(10), self.pin(21)), (1, 1))
        self.command('clock_step 100000')
        self.assertEqual((self.pin(10), self.pin(21)), (1, 0))

    def test_swap_masters_and_disconnect_routes(self):
        self.write(GPIO + 0x24, (1 << 14) | (1 << 6))  # DC low, SD powered
        for panel, card, clk, sdclk, cs, sdcs in [
                (SPI2, SPI3, 101, 66, 110, 71),
                (SPI3, SPI2, 66, 101, 71, 110)]:
            for pin, signal in [(42, clk), (45, clk + 2), (21, cs),
                                (39, sdclk), (38, sdclk + 2), (47, sdcs)]:
                self.write(OUT + 4 * pin, signal)
            self.write(IN + 4 * (sdclk + 1), 0x80 | 40)
            self.transfer(panel, b'\x40')  # TSC goes busy for 5 ms
            self.assertEqual(self.pin(41), 0, hex(panel))
            self.command('clock_step 6000000')
            for pin, signal in [(42, clk), (45, clk + 2), (21, cs)]:
                self.write(OUT + 4 * pin, 256)
                self.transfer(panel, b'\x40')
                self.assertEqual(self.pin(41), 1)
                self.write(OUT + 4 * pin, signal)
            # Command + address phases, then CRC and two response clocks.
            self.write(card + 0x18, (7 << 28) | 0x40)
            self.write(card + 0x14, 31 << 27)
            def cmd0():
                return self.transfer(card, b'\x95\xff\xff', DUPLEX | (3 << 30))
            self.assertIn(1, cmd0()[1:])
            self.write(IN + 4 * (sdclk + 1), 0x80 | 39)
            self.assertEqual(cmd0(), b'\xff' * 3)
            self.write(IN + 4 * (sdclk + 1), 0x80 | 40)
            self.write(card + 0x20, 0x3f)
            self.assertEqual(cmd0(), b'\xff' * 3)
            self.write(card + 0x20, 0x3e)
            self.write(GPIO + 8, 1 << 6)
            self.assertEqual(cmd0(), b'\xff' * 3)
            self.write(GPIO + 12, 1 << 6)

    def test_spi3_interrupt(self):
        status = 0x600c218c
        mask = (1 << 21) | (1 << 22)
        self.write(SPI3 + 0x34, 1 << 12)
        self.transfer(SPI3, b'\xff')
        self.assertEqual(self.read(status) & mask, 1 << 22)
        self.write(SPI3 + 0x38, 1 << 12)
        self.assertEqual(self.read(status) & mask, 0)

    def test_keys_and_latch(self):
        self.command('clock_step 2000000000')
        def press(key, down):
            self.qmp('qom-set', path='/machine/eego_a4-keys', property=key, value=down)
        for key, pin, active in [('up', 5, 0), ('down', 7, 0), ('power', 8, 1)]:
            self.assertNotEqual(self.pin(pin), active)
            press(key, True)
            self.assertEqual(self.pin(pin), active)
            press(key, False)
            self.assertNotEqual(self.pin(pin), active)
        self.write(GPIO + 8, 16)
        self.write(GPIO + 0x24, 16)
        self.write(GPIO + 12, 16)
        press('up', True)
        self.assertEqual(self.read(GPIO + 0x20), 16)
        press('power', True)
        press('power', False)
        self.assertEqual(self.read(GPIO + 0x20), 0)
        self.assertEqual(self.pin(8), 1)  # new cold-boot hold


class LegacyA4(boot.StockBootHarness):
    machine = 'eego_a4,gauge=adc,frontlight=off'

    def test_battery_and_population(self):
        names = {child['name'] for child in self.qmp('qom-list', path='/machine')}
        self.assertNotIn('cw2015', names)
        self.assertNotIn('lm3630a', names)
        self.assertIn('gslx680', names)
        self.assertIn('bm8563', names)
        self.assertEqual(self.read(0x6000706c) & 3, 1)  # BLK_VERSION_MAJOR
        self.write(0x6000880c, 1 << 28)  # ADC1 channel 9, GPIO10
        self.assertEqual(self.read(0x6000880c) & 0xffff, 2780)
