"""ESP32-S3 matrix routing on the Sticky shared display/card bus."""
from importlib import import_module

boot = import_module('eink-qemu.tests.test_x4pro_boot')
GPIO = 0x60004000
MUX = 0x60009000
SPI2 = 0x60024000
SPI3 = 0x60025000
MOSI, MISO, SIO = 1 << 27, 1 << 28, 1 << 17
CS, DC = 1 << 15, 1 << 16
PANEL = '/machine/peripheral/panel'


class StickyRoutes(boot.StockBootHarness):
    machine = 'sticky,panel=ssd2677'
    flash_size = 32 << 20
    extra_qemu_args = ["-global", "x4pro-keys.power-boot-ms=0"]

    def setUp(self):
        super().setUp()
        for pin in (8, 12, 13, 14, 15, 16, 17):
            self.write(MUX + 4 * (pin + 1), 0x1200)  # matrix, input enabled
        self.output(13, 101)
        self.output(14, 103)
        self.output(15, 110)
        self.input(103, 14)
        self.write(GPIO + 8, DC | (1 << 8) | (1 << 17))
        self.write(GPIO + 0x24, DC | (1 << 8) | (1 << 17))
        self.write(GPIO + 0x0c, 1 << 17)
        self.write(GPIO + 8, 1 << 17)
        self.write(GPIO + 0x14, 1 << 15)
        self.write(GPIO + 0x30, 1 << 15)
        self.write(SPI2 + 0x20, 0x3e)
        self.write(SPI2 + 0x0c, 7 << 12)
        self.command('clock_step 10000000')

    def output(self, pin, signal):
        self.write(GPIO + 0x554 + 4 * pin, signal)

    def input(self, signal, pin):
        self.write(GPIO + 0x154 + 4 * signal, 0x80 | pin)

    def start(self, user, value, bits=8):
        self.write(SPI2 + 0x10, user)
        self.write(SPI2 + 0x98, value)
        self.write(SPI2 + 0x1c, bits - 1)
        self.write(SPI2, 1 << 23)  # UPDATE
        self.write(SPI2, 1 << 24)  # USR

    def exchange(self, user, value=0):
        self.start(user, value)
        self.command('clock_step 100000')
        return self.read(SPI2 + 0x98) & 255

    def test_three_wire_uses_d_without_q(self):
        # SPI_DEVICE_HALFDUPLEX | SPI_DEVICE_3WIRE, no SD MISO installed.
        self.write(GPIO + 0x0c, DC)
        self.exchange(MOSI | SIO, 0x70)
        self.write(GPIO + 8, DC)
        self.assertEqual(self.exchange(MISO | SIO), 7)
        self.write(GPIO + 0x0c, DC)
        self.exchange(MOSI | SIO, 0x70)
        self.write(GPIO + 8, DC)
        self.input(103, 14 | 64)
        self.assertEqual(self.exchange(MISO | SIO), 7 ^ 255)

    def test_released_miso_reads_high(self):
        self.input(102, 12)
        self.write(MUX + 4 * 13, 0x1300)  # GPIO12 input and pull-up
        self.write(SPI2 + 0x20, 0x3f)
        self.assertEqual(self.exchange(MISO), 255)

    def test_matrix_input_constant_and_inversion(self):
        for source, expected in [(0x3c, 0), (0x38, 255), (0x38 | 64, 0)]:
            with self.subTest(source=source):
                self.input(102, source)
                self.assertEqual(self.exchange(MISO), expected)

    def test_cs_output_enable_from_gpio(self):
        self.write(MUX + 4 * 16, 0x1300)
        self.output(15, 110 | (1 << 10))  # GPIO_ENABLE owns OE
        self.write(GPIO + 0x28, CS)
        self.start(MOSI, 0x04)
        self.assertTrue(self.read(GPIO + 0x3c) & CS)
        self.write(GPIO + 0x24, CS)
        self.assertFalse(self.read(GPIO + 0x3c) & CS)
        self.output(15, 110 | (3 << 10))  # inverted OE
        self.assertTrue(self.read(GPIO + 0x3c) & CS)

    def test_spi_data_inversion(self):
        self.output(14, 103 | (1 << 9))
        self.write(GPIO + 0x0c, DC)
        self.exchange(MOSI, 0xfb)  # inverted on GPIO14 gives 04 (power on)
        self.assertTrue(self.qmp('qom-get', path=PANEL, property='busy'))

    def test_gpio_function_zero_on_gpio13(self):
        self.write(MUX + 4 * 14, 0x200)  # Table 6.12-1, GPIO13 functions 0 and 1
        self.write(GPIO + 0x0c, DC)
        self.exchange(MOSI, 4)
        self.assertTrue(self.qmp('qom-get', path=PANEL, property='busy'))

    def test_only_last_bit_routed(self):
        self.write(GPIO + 0x0c, DC)
        self.output(13, 256)
        self.write(SPI2 + 12, (15 << 18) | (63 << 12))
        self.start(MOSI, 4)
        self.command('clock_step 95000')  # 7 of 8 clocks already gone
        self.output(13, 101)
        self.command('clock_step 100000')
        self.assertFalse(self.qmp('qom-get', path=PANEL, property='busy'))

    def test_keep_cs_between_transactions(self):
        self.write(SPI2 + 0x20, (1 << 30) | 0x3e)
        self.exchange(MOSI, 0)
        self.assertFalse(self.read(GPIO + 0x3c) & CS)
        # spi_master programs cs_keep_active for the *next* transfer.
        self.write(SPI2 + 0x20, 0x3e)
        self.assertFalse(self.read(GPIO + 0x3c) & CS)
        self.exchange(MOSI, 0)
        self.assertTrue(self.read(GPIO + 0x3c) & CS)

    def test_spi3_module_reset(self):
        self.write(SPI3 + 0x20, 0x3f)
        self.write(0x600c0020, 1 << 16)
        self.write(0x600c0020, 0)
        # TRM register 30.9: SPI3 only has CS0..2. Bits 5:3 are reserved.
        self.assertEqual(self.read(SPI3 + 0x20) & 0x3f, 6)
        self.assertEqual(self.read(SPI3 + 0x10), 0x800000c0)

    def test_pause_and_reset_in_flight(self):
        self.start(MOSI, 4)
        self.write(0x600c0018, 1 << 16)
        self.command('clock_step 100000')
        self.assertEqual(self.read(SPI2), 1 << 24)
        self.write(0x600c0018, (1 << 16) | (1 << 6))
        self.command('clock_step 100000')
        self.assertFalse(self.read(SPI2))
        self.start(MOSI, 4)
        self.write(0x600c0020, 1 << 6)
        self.write(0x600c0020, 0)
        self.command('clock_step 100000')
        self.assertFalse(self.read(SPI2 + 0x3c))
        self.assertTrue(self.read(GPIO + 0x3c) & CS)

    def test_spi3_clock_off(self):
        self.write(0x600c0018, 0xfffeffff)
        self.write(SPI3 + 0x10, MOSI)
        self.write(SPI3 + 0x1c, 7)
        self.write(SPI3, 1 << 24)
        self.command('clock_step 100000')
        self.assertFalse(self.read(SPI3 + 0x3c) & (1 << 12))

    def test_global_hold(self):
        self.write(GPIO + 0x24, 1 << 10)
        self.write(0x60008088, 1 << 21)
        self.write(GPIO + 8, 1 << 10)
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 10))
        self.write(0x60008088, 0)
        self.assertTrue(self.read(GPIO + 0x3c) & (1 << 10))
        self.write(0x60008094, 1 << 15)
        self.write(GPIO + 0x18, 1 << 15)
        self.assertTrue(self.read(GPIO + 0x40) & (1 << 15))
        self.write(0x60008094, 1 << 14)
        self.assertFalse(self.read(GPIO + 0x40) & (1 << 15))

    def test_digital_pad_hold(self):
        self.write(GPIO + 0x14, 3 << 13)
        self.write(GPIO + 0x30, 3 << 13)
        self.write(0x600080dc, 3 << 24)  # hold GPIO45 and GPIO46 high
        self.write(GPIO + 0x18, 3 << 13)
        self.command('clock_step 2000000')
        self.assertTrue(self.qmp('qom-get', path='/machine', property='powered'))

        self.assertEqual(self.read(GPIO + 0x40) & (3 << 13), 3 << 13)
        self.write(0x600080dc, 0)
        self.command('clock_step 2000000')
        self.assertFalse(self.qmp('qom-get', path='/machine', property='powered'))

    def test_held_card_power_across_deep_sleep(self):
        self.write(GPIO + 0x0c, 1 << 10)
        self.write(GPIO + 0x24, 1 << 10)
        self.write(0x600080d8, 1 << 10)
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 10))
        self.write(0x60008090, 1 << 31)
        self.write(0x60008004, 13600)
        self.write(0x60008008, 1 << 16)
        self.write(0x6000803c, 8 << 15)
        self.write(0x60008018, 1 << 31)
        self.command('clock_step 110000000')
        self.qmp('query-status')
        self.assertEqual(self.read(0x60008038) & 63, 5)
        self.assertFalse(self.read(GPIO + 0x3c) & (1 << 10))

        self.assertEqual(self.read(0x600080d8), 1 << 10)
        self.write(0x600080d8, 0)
        self.assertTrue(self.read(GPIO + 0x3c) & (1 << 10))

    def test_detached_hardware_ss_does_not_become_gpio(self):
        self.write(GPIO + 0x28, CS)
        self.write(GPIO + 0x0c, CS)
        self.write(GPIO + 0x24, CS)
        self.write(SPI2 + 0x20, 0x3f)
        # U0RTS is a separate IO_MUX function, disconnected from GPIO_OUT.
        self.write(MUX + 4 * 16, 0x2200)
        before = self.read(GPIO + 0x3c) & CS
        self.write(GPIO + 8, CS)
        self.assertEqual(self.read(GPIO + 0x3c) & CS, before)

    def test_strap_pad_reset_configuration(self):
        # TRM Table 6.12-1, reset code 2 on both strapping pads.
        for pin in (45, 46):
            with self.subTest(pin=pin):
                mux = self.read(MUX + 4 * (pin + 1))
                self.assertEqual(mux & 0x380, 0x280)  # IE and WPD, no WPU
                self.assertFalse(self.read(GPIO + 0x40) & (1 << (pin - 32)))


class Winbond(boot.StockBootHarness):
    machine = 'sticky'
    flash_size = 32 << 20
    spi = 0x60002000

    def transfer(self, opcode, addr=None, data=None):
        user = 1 << 31
        if addr is not None:
            user |= 1 << 30
            self.write(self.spi + 4, addr)
            self.write(self.spi + 0x1c, 31 << 26)
        if data is not None:
            user |= 1 << 27
            self.write(self.spi + 0x24, 31)
            self.write(self.spi + 0x58, data)
        elif opcode not in (6, 0xb7, 0xe9):
            user |= 1 << 28
            self.write(self.spi + 0x28, 31 if addr is not None else 7)
        self.write(self.spi + 0x18, user)
        self.write(self.spi + 0x20, (7 << 28) | opcode)
        self.write(self.spi, 1 << 18)
        return self.read(self.spi + 0x58)

    def test_address_mode_status(self):
        self.assertEqual(self.transfer(0x15) & 1, 0)
        self.transfer(0xb7)
        self.assertEqual(self.transfer(0x15) & 1, 1)
        self.transfer(0xe9)
        self.assertEqual(self.transfer(0x15) & 1, 0)

    def test_page_program_clears_write_enable(self):
        self.transfer(6)
        self.transfer(0x12, 0x1010000, 0x12345678)
        self.command('clock_step 10000000')
        self.assertEqual(self.transfer(0x13, 0x1010000), 0x12345678)
        self.assertEqual(self.transfer(5) & 3, 0)

    def test_page_program_wraps_in_page(self):
        self.transfer(6)
        self.transfer(0x12, 0x10100fe, 0x12345678)
        self.command('clock_step 10000000')
        self.assertEqual(self.transfer(0x13, 0x10100fc), 0x5678ffff)
        self.assertEqual(self.transfer(0x13, 0x1010000), 0xffff1234)
        self.assertEqual(self.transfer(0x13, 0x1010100), 0xffffffff)
