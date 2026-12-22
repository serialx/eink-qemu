"""Shared saved-flash fixture for the Python, Rust and browser writers."""
from importlib import import_module
import struct
import sys
import zlib

mkflash = import_module('eink-qemu.mkflash')
mknvs = import_module('eink-qemu.mknvs')


def saved(value):
    table = mkflash.partition_table(text="""priv,data,nvs,0x9000,4K,readonly
nvs,data,nvs,0xb000,12K,
app0,app,ota_0,0x10000,1M,
""")
    entry = mknvs.entry
    first = bytearray(mknvs.page([entry(0, 'hw_calib', 1), entry(1, 'screenType', 2),
                                 entry(1, 'region', 4), entry(0, 'other', 2)]))
    first[0] = 0xfc  # FULL
    first[32] &= ~12  # Deleted old screenType
    second = bytearray(mknvs.page([entry(2, 'screenType', 9), entry(1, 'screenType', value)]))
    second[4] = 1
    struct.pack_into('<I', second, 28, zlib.crc32(second[4:28], 0xffffffff))
    corrupt = bytearray(mknvs.page([entry(0, 'hw_calib', 2)]))
    corrupt[28] ^= 1  # Bad page CRC, intact entry CRC
    return table.ljust(0x3000, b'\xff') + first + second + corrupt


if __name__ == '__main__':
    sys.stdout.buffer.write(saved(int(sys.argv[1])))
