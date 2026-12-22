#!/usr/bin/env python3
"""Choose EEGO A4 machine options and touch calibration from the flash at launch time."""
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


def profile(path):
    app = boot_app(Path(path).read_bytes())
    international = json.loads((HERE / "profiles/eego-global.json").read_text())
    if app[80:112].split(b"\0")[0] == international["detect"]["project"].encode():
        return international
    china = json.loads((HERE / "profiles/eego-china.json").read_text())
    if all(s.encode() + b"\0" in app for s in china["detect"]["image_strings"]):
        return china
    return {}


def launch_options(path, extra):
    settings = profile(path)
    machine = "eego_a4"
    for key, value in settings.get("machine_options", {}).items():
        if not any(part.startswith(key + "=") for arg in extra for part in arg.split(",")):
            machine += f",{key}={value}"
    manual = any("gslx680" in arg and "touch-map" in arg for arg in extra)
    return machine, None if manual else settings.get("touch_map")


if __name__ == "__main__":
    machine, mapping = launch_options(sys.argv[1], sys.argv[2:])
    print(machine, mapping or "", sep=":")
