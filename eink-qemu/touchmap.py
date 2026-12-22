#!/usr/bin/env python3
"""Choose EEGO A4 touch calibration from the flash at launch time."""
import json
from pathlib import Path
import struct
import sys
import zlib

if __package__:
    from .mkflash import HERE, TABLE_OFFSET, TABLE_SIZE, app_partition, read_partitions
else:
    from mkflash import HERE, TABLE_OFFSET, TABLE_SIZE, app_partition, read_partitions


def boot_app(image):
    """Follow ESP-IDF OTA selection so inactive images cannot affect touch."""
    try:
        parts = read_partitions(image[TABLE_OFFSET:TABLE_OFFSET + TABLE_SIZE])
    except ValueError:
        return image
    target = app_partition(parts)
    slots = sorted(p for p in parts if p[0] == 0 and 0x10 <= p[1] < 0x20)
    ota = next((p for p in parts if p[:2] == (1, 0)), None)
    if slots and ota:
        newest = 0
        for offset in (ota[2], ota[2] + 0x1000):
            data = image[offset:offset + 32]
            if len(data) < 32:
                continue
            seq, state, crc = struct.unpack("<I20xII", data)
            if (newest < seq < 0xffffffff and state not in (3, 4)
                    and zlib.crc32(data[:4], 0xffffffff) == crc):
                newest = seq
                target = slots[(seq - 1) % len(slots)]
    return image[target[2]:target[2] + target[3]] if target else b""


def full_range(path, extra):
    if any("gslx680" in arg and "full-range" in arg for arg in extra):
        return False
    detect = json.loads((HERE / "profiles/eego-china.json").read_text())["detect"]
    app = boot_app(Path(path).read_bytes())
    if app[80:112].split(b"\0")[0] == detect["exclude_project"].encode():
        return False
    return all(s.encode() + b"\0" in app for s in detect["image_strings"])


if __name__ == "__main__":
    sys.exit(0 if full_range(sys.argv[1], sys.argv[2:]) else 1)
