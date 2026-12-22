#!/usr/bin/env python3
"""Compose emulator flash from a release app, merged image, build dir, or dump.

Standalone apps use the board's bundled table unless --partitions is given.
Merged images retain their own layout. X4 Classic gets its factory panel setting in NVS.

Only Python's standard library is needed. App bytes are never modified.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import sys
import zlib

if __package__:
    from . import mknvs
else:
    import mknvs

FLASH_SIZE = 0x1000000
TABLE_OFFSET = 0x8000
TABLE_SIZE = 0xC00
HERE = Path(__file__).resolve().parent
BOOT_DIR = HERE / "boot"
CROSSPOINT = json.loads((HERE / "profiles" / "crosspoint.json").read_text())
SEEED = json.loads((HERE / "profiles" / "seeed.json").read_text())
CHIPS = {5: ("x3", "esp32c3"), 9: ("x4pro", "esp32s3")}
ENTRY = struct.Struct("<2sBBII16sI")
FLAGS = {"encrypted": 1, "readonly": 2}


RECORD = TABLE_OFFSET + TABLE_SIZE
RECORD_END = RECORD + 64
BOARDS = {"x3": 5, "x4": 5, "x4pro": 9, "x4c": 9, "picco": 9, "eego_a4": 9, "sticky": 9}


def image_record(image, *, check_chip=False):
    line, newline, _ = image[RECORD:RECORD_END].partition(b"\n")
    machine, offline = None, False
    if newline and line.startswith(b"eink-qemu "):
        for word in line.split(b" ")[1:]:
            if word == b"offline=1":
                offline = True
            elif word.startswith(b"machine=") and word[8:].isascii():
                board = word[8:].decode("ascii")
                if board in BOARDS:
                    machine = board
    # A dump may be encrypted. Only a recognizable ESP header can contradict the record.
    if check_chip and machine and image[0] == 0xE9:
        chip = struct.unpack_from("<H", image, 12)[0]
        if chip in CHIPS and BOARDS[machine] != chip:
            name = "ESP32-C3" if chip == 5 else "ESP32-S3"
            raise ValueError(f"{machine} does not take an {name} image")
    return machine, offline


def write_record(image, board, chip, offline=False):
    default = "sticky" if len(image) > FLASH_SIZE else CHIPS[chip][0]
    if (offline or board != default) and image[RECORD:RECORD_END] == b"\xff" * 64:
        line = f"eink-qemu machine={board}" + (" offline=1" if offline else "") + "\n"
        image[RECORD:RECORD + len(line)] = line.encode("ascii")


def flash_size(machine):
    return 2 * FLASH_SIZE if machine == "sticky" else FLASH_SIZE


def a4_profile(app):
    international = json.loads((HERE / "profiles/eego-global.json").read_text())
    if app[80:112].split(b"\0")[0] == international["detect"]["project"].encode():
        return international
    china = json.loads((HERE / "profiles/eego-china.json").read_text())
    if all(s.encode() + b"\0" in app for s in china["detect"]["image_strings"]):
        return china
    return {}


def device(path, chip, length=0, image=None):
    if length > FLASH_SIZE:
        return "sticky"
    hint = filename_device(path, chip)
    if chip == 9 and not hint and image is not None:
        app = boot_app(image)
        stock = json.loads((HERE / "profiles/xteink-stock.json").read_text())
        try:
            segments = check_segments(app) if app[:1] == b"\xe9" else []
        except ValueError:
            segments = []
        matches = [board for profile in (CROSSPOINT, stock)
                   for board, marker in profile["detect"]["board_markers"].items()
                   for start, end in segments
                   for _ in range(min(2, app.count(marker.encode(), start, end)))]
        if len(matches) == 1:
            return matches[0]
        if app[80:112].split(b"\0")[0] == SEEED["detect"]["project"].encode():
            return "sticky"
        if a4_profile(app):
            return "eego_a4"
    return hint or CHIPS[chip][0]


def filename_device(path, chip):
    tokens = [t.lower() for t in re.findall("[a-zA-Z0-9]+", Path(path).name)]
    if chip == 5:
        return "x3" if "x3" in tokens else "x4" if "x4" in tokens else None
    if "picco" in tokens:
        return "picco"
    if "sticky" in tokens:
        return "sticky"
    if "eego" in tokens or "eegoread" in tokens:
        return "eego_a4"
    if "x4pro" in tokens:
        return "x4pro"
    if chip == 9 and (any(t in ("x4c", "x4cla", "x4classic") for t in tokens)
                      or ("x4", "classic") in zip(tokens, tokens[1:])):
        return "x4c"
    return None


def detect_chip(data, machine=None):
    if len(data) < 24 and data.startswith(b"\xe9"):
        raise ValueError("The firmware file is incomplete. Download it again.")
    if len(data) < 24 or data[0] != 0xE9:
        raise ValueError("expected an ESP image header (0xE9 magic, at least 24 bytes)")
    chip = struct.unpack_from("<H", data, 12)[0]
    if chip not in CHIPS:
        raise ValueError(f"unsupported ESP chip ID {chip}; expected 5 (C3) or 9 (S3)")
    if machine and BOARDS.get(machine) != chip:
        raise ValueError(f"--machine {machine} conflicts with {CHIPS[chip][1]} image")
    return chip


APP_KEYWORDS = {"factory": 0x00, "test": 0x20, **{f"ota_{n}": 0x10 + n for n in range(16)},
                "tee_0": 0x30, "tee_1": 0x31}
DATA_KEYWORDS = {"ota": 0, "phy": 1, "nvs": 2, "coredump": 3, "nvs_keys": 4, "efuse": 5, "undefined": 6,
                 "esphttpd": 0x80, "fat": 0x81, "spiffs": 0x82, "littlefs": 0x83, "tee_ota": 0x90}
TYPE_KEYWORDS = {"app": 0, "data": 1, "bootloader": 2, "partition_table": 3}


def _parse_int(text, keywords=None):
    """gen_esp32part.py's parse_int: K/M suffixes, int(x, 0), then a keyword."""
    for letter, scale in (("k", 1024), ("m", 1024 * 1024)):
        if text.lower().endswith(letter):
            return _parse_int(text[:-1], keywords) * scale
    try:
        return int(text, 0)
    except ValueError:
        if not keywords:
            raise ValueError(f"invalid field value {text}") from None
        if text.lower() not in keywords:
            raise ValueError(f"value '{text}' is not valid; known keywords: {', '.join(keywords)}") from None
        return keywords[text.lower()]


def verify_partitions(parts, capacity=FLASH_SIZE):
    """ESP-IDF's table rules (gen_esp32part.py's verify), and board capacity.
    Each part is (name bytes, type, subtype, offset, size, flags)."""
    if not parts:
        raise ValueError("empty partition table")
    for name, kind, subtype, offset, size, flags in parts:
        label = name.decode(errors="replace")
        if not size or offset + size > capacity:
            raise ValueError(f"partition '{label}' ({size:#x} bytes at {offset:#x}) lies outside {capacity >> 20} MiB flash")
        align = 0x10000 if kind == 0 else 0x1000
        if offset % align:
            raise ValueError(f"partition '{label}' offset {offset:#x} is not aligned to {align:#x}")
        if kind == 0 and size % 0x1000:
            raise ValueError(f"app partition '{label}' size {size:#x} is not aligned to 0x1000")
        if kind == 1 and subtype in (0, 3) and flags & FLAGS["readonly"]:
            raise ValueError(f"partition '{label}' (OTA data or core dump) is always read-write and cannot be read-only")
        if kind == 1 and subtype == 2 and size < 0x3000 and not flags & FLAGS["readonly"]:
            raise ValueError(f"NVS partition '{label}' of {size:#x} bytes must be flagged readonly")
    names = [p[0] for p in parts]
    if len(set(names)) != len(names):
        raise ValueError("partition names must be unique")
    ordered = sorted(parts, key=lambda p: p[3])
    for i, part in enumerate(ordered):
        if part[3] < TABLE_OFFSET + 0x1000:
            raise ValueError(f"partition offset {part[3]:#x} is below {TABLE_OFFSET + 0x1000:#x}")
        if i and part[3] < ordered[i - 1][3] + ordered[i - 1][4]:
            raise ValueError(f"partition at {part[3]:#x} overlaps another")
    ota = [p for p in parts if p[1] == 1 and p[2] == 0]
    if len(ota) > 1:
        raise ValueError("found more than one OTA data partition (type data, subtype ota)")
    if ota and ota[0][4] != 0x2000:
        raise ValueError("the OTA data partition must have size 0x2000")


def partition_table(path=BOOT_DIR / "partitions.csv", text=None, capacity=FLASH_SIZE):
    """Encode a partition CSV in ESP-IDF's binary format, reading it as
    gen_esp32part.py does: fields split at every comma (no quoting), named or
    numeric types and subtypes in any case, int(x, 0) numbers with K/M
    suffixes, an empty data subtype meaning undefined, empty offsets placed
    after the previous partition (apps on 64 KiB), a negative size meaning
    "up to that offset", and the encrypted/readonly flags."""
    if text is None:
        text = Path(path).read_text()
    parts = []
    last_end = TABLE_OFFSET + 0x1000
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            name, kind, subtype, offset, size, flags = [f.strip() for f in (line + ",,,,").split(",")][:6]
            if not kind:
                raise ValueError("the type field can't be empty")
            kind = _parse_int(kind, TYPE_KEYWORDS)
            if kind in (2, 3):
                raise ValueError("bootloader and partition_table entries are not supported here")
            if not subtype:
                if kind == 0:
                    raise ValueError("an app partition cannot have an empty subtype")
                subtype = 0x06
            else:
                subtype = _parse_int(subtype, APP_KEYWORDS if kind == 0 else DATA_KEYWORDS if kind == 1 else None)
            if not 0 <= kind <= 0xFF or not 0 <= subtype <= 0xFF:
                raise ValueError("type or subtype out of range")
            if not size:
                raise ValueError("the size field can't be empty")
            size = _parse_int(size)
            if offset:
                offset = _parse_int(offset)
                if offset < last_end:
                    raise ValueError(f"partitions overlap: this one starts at {offset:#x}, "
                                     f"the previous one ends at {last_end:#x}")
            else:
                align = 0x10000 if kind == 0 else 0x1000
                offset = -(-last_end // align) * align
            if size < 0:
                size = -size - offset
            last_end = offset + size
            bits = 0
            for flag in flags.split(":"):
                if flag in FLAGS:
                    bits |= FLAGS[flag]
                elif flag:
                    raise ValueError(f"unknown flag '{flag}'")
            label = name.encode("utf-8")
            if len(label) > 16:
                raise ValueError(f"label '{name}' is longer than 16 bytes")
            if not (0 <= offset < 1 << 32 and 0 <= size < 1 << 32):
                raise ValueError("offset or size does not fit the table")
        except ValueError as error:
            raise ValueError(f"partition CSV line {number}: {error}") from None
        parts.append((label, kind, subtype, offset, size, bits))
    verify_partitions(parts, capacity)
    result = bytearray()
    for label, kind, subtype, offset, size, bits in parts:
        result.extend(ENTRY.pack(b"\xaa\x50", kind, subtype, offset, size, label, bits))
    result.extend(b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(result).digest())
    if len(result) > TABLE_SIZE:
        raise ValueError("partition table exceeds 0xC00 bytes")
    return bytes(result).ljust(TABLE_SIZE, b"\xff")


def read_partition_file(path, capacity=FLASH_SIZE):
    """A partition table file: a CSV or ESP-IDF's binary table."""
    data = Path(path).read_bytes()
    if data[:2] == b"\xaa\x50":
        table = data[:TABLE_SIZE].ljust(TABLE_SIZE, b"\xff")
    else:
        table = partition_table(text=data.decode("utf-8"), capacity=capacity)
    read_partitions(table, capacity)
    return table


def read_partitions(table, capacity=FLASH_SIZE):
    return [(kind, subtype, offset, size)
            for _, kind, subtype, offset, size, _ in partition_records(table, capacity)]


def partition_records(table, capacity):
    """Decode a binary partition table and check it with ESP-IDF's rules."""
    if not table or len(table) > 0x1000 or len(table) % ENTRY.size:
        raise ValueError("invalid partition table size")
    parts = []
    for pos in range(0, len(table), ENTRY.size):
        record = table[pos:pos + ENTRY.size]
        if record == b"\xff" * ENTRY.size:
            break
        if record[:2] == b"\xeb\xeb":
            if record[16:] != hashlib.md5(table[:pos]).digest():
                raise ValueError("partition table MD5 mismatch")
            break
        magic, kind, subtype, offset, size, name, flags = ENTRY.unpack(record)
        if magic != b"\xaa\x50":
            raise ValueError("invalid partition entry (bad magic)")
        parts.append((name.split(b"\0")[0], kind, subtype, offset, size, flags))
    verify_partitions(parts, capacity)
    return parts


def app_partition(entries, picco=False):
    """Where ESP-IDF's boot default puts the app: factory, else the lowest
    OTA slot. The Picco's stock layout keeps factory for recovery: ota_0."""
    def find(subtype):
        return next((p for p in entries if p[0] == 0 and p[1] == subtype), None)
    if picco:
        return find(0x10)
    return find(0) or next(filter(None, (find(n) for n in range(0x10, 0x20))), None)


def is_crosspoint(app):
    """Whether an app holds CrossPoint's NVS strings (NUL-terminated)."""
    return all(s.encode() + b"\0" in app for s in CROSSPOINT["detect"]["image_strings"])


def check_segments(app):
    """Check the unpadded input so erased flash cannot hide a short download."""
    incomplete = "The firmware file is incomplete. Download it again."
    segments = []
    pos = 24
    if len(app) < pos:
        raise ValueError(incomplete)
    for _ in range(app[1]):
        if pos + 8 > len(app):
            raise ValueError(incomplete)
        start = pos + 8
        pos += 8 + struct.unpack_from("<I", app, pos + 4)[0]
        if pos > len(app):
            raise ValueError(incomplete)
        segments.append((start, pos))
    return segments


def set_x4c_panel(image, panel):
    profile = json.loads((HERE / "profiles/x4c.json").read_text())
    if panel not in profile["panels"]:
        raise ValueError(f"unknown X4 Classic panel: {panel}")
    try:
        parts = partition_records(image[TABLE_OFFSET:TABLE_OFFSET + TABLE_SIZE], len(image))
    except ValueError:
        return  # An opaque dump has no usable partition table.
    for name, kind, subtype, offset, size, _ in parts:
        if (name, kind, subtype) == (b"nvs", 1, 2):
            mknvs.set_u8(memoryview(image)[offset:offset + size], profile["namespace"],
                         profile["key"], profile["panels"][panel])
            break


def compose(app, boot, table, machine=None, panel="uc8279-68"):
    chip = detect_chip(app, machine)
    check_segments(app)
    if detect_chip(boot) != chip:
        raise ValueError("bootloader and app chips differ")
    if len(boot) > TABLE_OFFSET:
        raise ValueError("bootloader overlaps partition table")
    capacity = flash_size(machine)
    entries = read_partitions(table, capacity)
    target = app_partition(entries, machine == "picco")
    if target is None:
        raise ValueError("the partition table has no " + ("ota_0 app" if machine == "picco" else "factory or OTA app") + " partition")
    _, subtype, app_offset, app_size = target
    if len(app) > app_size:
        raise ValueError(f"app ({len(app)} bytes) exceeds its partition ({app_size:#x} bytes at "
                         f"{app_offset:#x}); give the firmware's own table with --partitions")
    flash = bytearray(b"\xff" * capacity)
    flash[:len(boot)] = boot
    flash[TABLE_OFFSET:TABLE_OFFSET + len(table)] = table
    flash[app_offset:app_offset + len(app)] = app
    if 0x10 <= subtype < 0x20 and any(p[0] == 0 and p[1] == 0 for p in entries):
        # Boot the OTA slot, not the factory app: an ESP-IDF select entry with
        # sequence n+1, erased label, VALID state and the sequence CRC.
        ota = next((p for p in entries if p[0] == 1 and p[1] == 0), None)
        if ota is None:
            raise ValueError("the app goes to an OTA slot beside a factory app, but there is no OTA data partition")
        sequence = subtype - 0x10 + 1
        struct.pack_into("<I", flash, ota[2], sequence)
        struct.pack_into("<II", flash, ota[2] + 24, 2, zlib.crc32(struct.pack("<I", sequence), 0xFFFFFFFF))
    # The A4 factory image initializes both OTA sectors like Arduino boot_app0.bin.
    if machine == "eego_a4" and target == (0, 0x10, 0x10000, 0x770000) and (1, 0, 0xe000, 0x2000) in entries:
        struct.pack_into("<I", flash, 0xe000, 1)
        struct.pack_into("<I", flash, 0xe01c, zlib.crc32(flash[0xe000:0xe004], 0xffffffff))
        struct.pack_into("<I", flash, 0xf000, 0)
    seed = CROSSPOINT["nvs_seed"]
    board = machine or CHIPS[chip][0]
    nvs = next((p for p in entries if p[0] == 1 and p[1] == 2), None)
    if board in seed["machines"] and is_crosspoint(app) and nvs:
        flash[nvs[2]:nvs[2] + nvs[3]] = mknvs.from_seed(nvs[3], seed)
    if board == "x4c":
        set_x4c_panel(flash, panel)
    write_record(flash, board, chip)
    return bytes(flash)


def build_files(directory):
    files = sorted(p for p in directory.glob("*") if p.is_file())
    nested = sorted(p for p in directory.glob("*/*") if p.is_file())

    def unique(paths, description):
        if len(paths) != 1:
            raise ValueError(f"need exactly one {description} in {directory}; found {len(paths)}")
        return paths[0]

    boot = unique([p for p in files + nested if p.name == "bootloader.bin"], "bootloader.bin")
    table = unique([p for p in files + nested if p.match("partition*.bin")], "partition*.bin")
    app = directory / "firmware.bin"
    if not app.is_file():
        app = unique([p for p in files if p.suffix == ".bin" and p != boot
                      and not p.match("partition*.bin")], "app .bin")
    return app, boot.read_bytes(), table.read_bytes()


def boot_app(image):
    """Follow ESP-IDF OTA selection so inactive images cannot affect launch settings."""
    try:
        parts = read_partitions(image[TABLE_OFFSET:TABLE_OFFSET + TABLE_SIZE], max(2 * FLASH_SIZE, len(image)))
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


def seed_seeed(image, board, entries):
    seed = SEEED["nvs_seed"]
    if board not in seed["machines"] or image[RECORD:RECORD_END] != b"\xff" * 64:
        return False
    detect = SEEED["detect"]
    # Check the ESP app descriptor, not the name of the downloaded file.
    app = boot_app(image)
    nvs = next(((offset, size) for kind, subtype, offset, size in entries if (kind, subtype) == (1, 2)), None)
    if not nvs or app[:1] != b"\xe9" or app[12:14] != b"\x09\x00":
        return False
    desc = app[32:112]
    if (desc[:4] != b"\x32\x54\xcd\xab" or desc[16:48].split(b"\0")[0] != detect["version"].encode()
            or desc[48:80].split(b"\0")[0] != detect["project"].encode()):
        return False
    offset, size = nvs
    if image[offset:offset + size] != b"\xff" * size:
        return False
    image[offset:offset + size] = mknvs.from_seed(size, seed)
    return True


def make_flash(source, machine=None, partitions=None, seed=True, panel="uc8279-68"):
    source = Path(source)
    if source.is_dir():
        path, boot, own = build_files(source)
        app = path.read_bytes()
        board = machine or device(path, detect_chip(app), len(app), app)
        table = read_partition_file(partitions, flash_size(board)) if partitions else own
        return compose(app, boot, table, machine=board, panel=panel)
    data = source.read_bytes()
    dump = len(data) in (FLASH_SIZE, 2 * FLASH_SIZE)
    if dump and not machine:
        # Encrypted dumps may have no readable header.
        chip = 5 if data[0] == 0xE9 and data[12:14] == b"\x05\x00" else 9
    else:
        chip = detect_chip(data, machine)
    merged = data[TABLE_OFFSET:TABLE_OFFSET + 2] == b'\xaa\x50'
    recorded = image_record(data, check_chip=True)[0] if not machine and (dump or merged) else None
    board = machine or recorded or device(source, chip, len(data), data)
    capacity = flash_size(board)
    if len(data) > capacity:
        raise ValueError(f"firmware exceeds {capacity >> 20} MiB flash on {board}")
    table = read_partition_file(partitions, capacity) if partitions else None
    if (dump or merged) and table:
        raise ValueError("--partitions is for an app .bin or a build directory; "
                         "a merged image or flash dump has its own table")
    if dump:
        # Dumps may be encrypted or have no boot header.
        if chip == 5 and board == "sticky":
            raise ValueError("firmware exceeds 16 MiB flash on ESP32-C3")
        if board == "x4c":
            image = bytearray(data)
            set_x4c_panel(image, panel)
            return bytes(image)
        return data.ljust(capacity, b"\xff")
    detect_chip(data, board)
    if merged:
        if len(data) < TABLE_OFFSET + TABLE_SIZE:
            raise ValueError('truncated merged firmware partition table')
        entries = read_partitions(data[TABLE_OFFSET:TABLE_OFFSET + TABLE_SIZE], capacity)
        has_app = False
        for kind, _, offset, size in entries:
            if kind != 0 or offset >= len(data) or data[offset] != 0xE9:
                continue
            app = memoryview(data)[offset:offset + size]
            check_segments(app)
            has_app |= struct.unpack_from("<H", app, 12)[0] == chip
        if not has_app:
            raise ValueError('merged firmware has no matching application image')
        image = bytearray(data)
        image.extend(b'\xff' * (capacity - len(data)))
        if board == "x4c":
            set_x4c_panel(image, panel)
        offline = seed and seed_seeed(image, board, entries)
        write_record(image, board, chip, offline)
        return bytes(image)
    boot = (BOOT_DIR / f"bootloader-{CHIPS[chip][1]}.bin").read_bytes()
    if table is None:
        layout = {"picco": "partitions-picco.csv", "eego_a4": "partitions-eego-a4.csv"}
        table = partition_table(BOOT_DIR / layout.get(board, "partitions.csv"))
    return compose(data, boot, table, board, panel)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="app or merged .bin, build directory, or 16/32 MiB image")
    parser.add_argument("output", type=Path)
    parser.add_argument("--machine", choices=BOARDS,
                        help="select the board's app layout and check the detected chip")
    parser.add_argument("--partitions", type=Path, metavar="CSV|BIN",
                        help="partition table for an app or build directory (default: "
                             "the bundled layout for this board)")
    parser.add_argument("--panel", default=os.environ.get("X4PANEL") or "uc8279-68",
                        help="X4 Classic factory panel (default: X4PANEL or uc8279-68)")
    parser.add_argument("--no-seed", action="store_true", help="leave Seeed NVS erased to show its first-run guide")
    args = parser.parse_args()
    try:
        image = make_flash(args.source, args.machine, args.partitions, seed=not args.no_seed, panel=args.panel)
        if args.machine:
            path = build_files(args.source)[0] if args.source.is_dir() else args.source
            hint = filename_device(path, 5 if args.machine in ("x3", "x4") else 9)
            recorded, _ = image_record(image)
            if recorded and recorded != args.machine:
                hint = recorded
            if hint and hint != args.machine:
                print(f"warning: {path.name} suggests {hint}, using --machine {args.machine}", file=sys.stderr)
        args.output.write_bytes(image)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"mkflash: {exc}\n")
    print(f"wrote {args.output} ({len(image)} bytes)")


if __name__ == "__main__":
    main()
