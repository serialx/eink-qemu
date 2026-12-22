#!/usr/bin/env python3
"""Inspect launch settings and EEGOREAD A4 calibration in the current flash."""
import os
from pathlib import Path
import sys

if __package__:
    from .mkflash import a4_profile, boot_app, device, flash_size, image_record, RECORD_END, set_x4c_panel
else:
    from mkflash import a4_profile, boot_app, device, flash_size, image_record, RECORD_END, set_x4c_panel


OFFLINE = "This image has made-up Seeed account settings, so Wi-Fi stays off. Compose it with --no-seed to use Wi-Fi."


def inspect_flash(path):
    with open(path, "rb") as f:
        header = f.read(RECORD_END)
        size = os.fstat(f.fileno()).st_size
    chip = 5 if header[12:13] == b"\x05" else 9
    if size > 16 << 20 and chip == 5 and header[:1] == b"\xe9":
        sys.exit("ESP32-C3 flash cannot exceed 16 MiB.")
    explicit = os.environ.get("X4MACHINE", "").partition(",")[0]
    try:
        recorded, offline = image_record(header, check_chip=not explicit)
    except ValueError as exc:
        sys.exit(str(exc))
    image = None
    if not explicit and not recorded and chip == 9 and size <= 16 << 20:
        image = Path(path).read_bytes()
    machine = explicit or recorded or device(path, chip, size, image)
    if explicit and recorded and recorded != explicit:
        print(f"warning: image suggests {recorded}, using X4MACHINE={explicit}", file=sys.stderr)
    sizes = (flash_size(machine),) if machine in ("eego_a4", "sticky") else (2 << 20, 4 << 20, 8 << 20, 16 << 20)
    if size not in sizes:
        sys.exit(f'Expected a complete flash image for {machine}. Run python3 eink-qemu/mkflash.py "{path}" "{path}.flash.bin" first.')
    if offline:
        if os.environ.get("X4WIFI_MODE") or os.environ.get("X4BR"):
            sys.exit(OFFLINE)
        print(OFFLINE, file=sys.stderr)
    return machine, offline


def machine_options(machine):
    args = os.environ.get("X4MACHINE") or machine
    panel = os.environ.get("X4PANEL", "")
    if machine in ("x4", "x4pro", "x4c", "sticky"):
        for option in args.split(",")[1:]:
            if option.startswith("panel="):
                return args, option[6:]
        if panel:
            args += ",panel=" + panel
    return args, panel


def configure_x4c(path, panel):
    # Only the working copy belongs to the emulator.
    import mmap
    with open(path, "r+b") as f, mmap.mmap(f.fileno(), 0) as image:
        set_x4c_panel(image, panel or "uc8279-68")


def launch_options(path, extra):
    settings = a4_profile(boot_app(Path(path).read_bytes()))
    machine, _ = machine_options("eego_a4")
    for key, value in settings.get("machine_options", {}).items():
        if not any(part.startswith(key + "=") for arg in [machine, *extra] for part in arg.split(",")):
            machine += f",{key}={value}"
    manual = any("gslx680" in arg and "touch-map" in arg for arg in extra)
    return machine, None if manual else settings.get("touch_map")


if __name__ == "__main__":
    if sys.argv[1] == "--x4c-panel":
        configure_x4c(sys.argv[2], sys.argv[3])
        sys.exit(0)
    if sys.argv[1] == "--inspect":
        machine, offline = inspect_flash(sys.argv[2])
        args, panel = machine_options(machine)
        print(int(offline), panel, args, sep=":")
        sys.exit(0)
    machine, mapping = launch_options(sys.argv[1], sys.argv[2:])
    print(machine, mapping or "", sep=":")
