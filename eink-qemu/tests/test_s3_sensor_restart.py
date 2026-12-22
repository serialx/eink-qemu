"""The automatic STOP after a repeated-start NACK must free the bus."""
from importlib import import_module

sensors = import_module('eink-qemu.tests.test_sticky_sensors')


class StickyRestart(sensors.SensorBus):
    machine = 'sticky'
    flash_size = 32 << 20

    def test_busy_measurement_then_other_slave(self):
        self.assertEqual(self.transfer(0x6a, [0x0f], 1), b'\x6a')
        # SHT40 is converting when the read address appears.
        self.transfer(0x44, [0xfd], 6, nack=True)
        self.assertFalse(self.read(self.base + 8) & (1 << 4))  # BUS_BUSY
        self.assertEqual(self.transfer(0x6a, [0x0f], 1), b'\x6a')
