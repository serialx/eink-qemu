"""A powered external sensor survives an ESP32-S3 deep sleep reset."""
from importlib import import_module

sensors = import_module('eink-qemu.tests.test_sticky_sensors')
sleep = import_module('eink-qemu.tests.test_s3_sleep')


class StickySleep(sensors.SensorBus):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_accel_config_across_timer_wake(self):
        self.write(0x60004014, 3 << 13)
        self.write(0x60004030, 3 << 13)
        self.qmp('qom-set', path='/machine', property='external-power', value=True)
        self.transfer(0x6a, [0x10, 0x4a])
        self.assertEqual(self.transfer(0x6a, [0x10], 1), b'\x4a')
        self.base = 0x60008000
        sleep.S3Sleep.sleep_until(self, 13600, deep=True)
        self.command('clock_step 110000000')
        self.qmp('query-status')
        self.assertEqual(self.read(self.base + 0x38) & 63, 5)
        self.base = 0x60027000
        self.assertEqual(self.transfer(0x6a, [0x10], 1), b'\x4a')

    def test_measurement_across_reset(self):
        self.transfer(0x44, [0xfd])
        self.qmp('system_reset')
        self.command('clock_step 7000000')
        self.assertEqual(sensors.Environment.sample(self), (25465, 26738))

    def test_touch_config_across_reset(self):
        self.base = 0x60013000
        self.transfer(0x5d, [0x80, 0x48, 0xc0, 3, 0x40, 6])
        self.transfer(0x5d, [0x81, 0, 1])
        self.qmp('system_reset')
        self.assertEqual(self.transfer(0x5d, [0x81, 0x46], 4),
                         bytes.fromhex('c0 03 40 06'))
        self.write(0x60004024, 1 << 21)  # strap address 0x5d
        self.write(0x60004030, 1 << 10)  # disable TOUCH_EN, GPIO42
        self.transfer(0x5d, nack=True)
        self.write(0x60004014, 1 << 10)
        self.assertEqual(self.transfer(0x5d, [0x81, 0x46], 4),
                         bytes.fromhex('e0 01 20 03'))

    def test_remove_sensor_supply(self):
        self.command('clock_step 3100000000')  # release the boot key
        self.transfer(0x6a, [0x10, 0x4a])
        self.transfer(0x44, [0xfd])
        self.write(0x60004030, 3 << 13)  # GPIO45 and GPIO46 low
        self.command('clock_step 8000000')
        self.assertFalse(self.qmp('qom-get', path='/machine', property='powered'))
        self.transfer(0x6a, nack=True)
        self.transfer(0x44, nack=True)
        self.base = 0x60013000
        self.transfer(0x5d, nack=True)
        self.qmp('qom-set', path='/machine/sticky-keys', property='power',
                 value=True)
        self.qmp('query-status')
        self.base = 0x60027000
        self.assertEqual(self.transfer(0x6a, [0x10], 1), b'\x00')
        self.transfer(0x44, count=6, nack=True)
        self.transfer(0x44, [0xfd])
