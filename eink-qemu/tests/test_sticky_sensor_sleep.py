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
