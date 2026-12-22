#!/usr/bin/env python3
"""Boot a flash image headless and run a script of steps against it.

usage: drive.py flash.bin sd.img log.txt STEP...
steps:  wait:SECONDS     press:KEY[:MS]     touch:X,Y[:MS]    shot:FILE.png
        hmp:COMMAND      (any monitor command, output printed)
KEY: up|down|power on S3 boards (also home on X4 Pro and EEGO A4); back|confirm|left|right|up|down|power on the X3/X4.
The machine follows the image's chip (X4MACHINE=x3|x4|x4pro|picco|eego_a4|sticky overrides).
X4PANEL selects the display on X4 and Sticky (default ssd1677) and X4 Pro (default uc8279-68).
X4CONSOLE selects uart0 (Sticky default) or usb (default elsewhere).
The command-line tool (eink-qemu/cli, eink-qemu/desktop/cli/README.md) does
this and more: waits on the log and the screen, heaps, comparisons."""
import os, socket, subprocess, sys, time
from mkflash import device, flash_size
from touchmap import launch_options

here = os.path.dirname(os.path.abspath(__file__))
img, sd, log, steps = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
with open(img, "rb") as f:
    header = f.read(13)
    chip = header[12] if len(header) == 13 else None
size = os.path.getsize(img)
machine = os.environ.get("X4MACHINE") or device(img, chip, size)
sizes = (flash_size(machine),) if machine in ("eego_a4", "sticky") else (2 << 20, 4 << 20, 8 << 20, 16 << 20)
if size not in sizes:
    sys.exit(f'Expected a complete flash image for {machine}. Run python3 eink-qemu/mkflash.py "{img}" "{img}.flash.bin" first.')
qemu = os.path.join(here, "..", "build", "qemu-system-riscv32" if machine in ("x3", "x4") else "qemu-system-xtensa")
if not os.path.exists(qemu):    # release archives have the binaries in bin/
    qemu = os.path.join(here, "..", "bin", os.path.basename(qemu))
keys = "x3-keys" if machine in ("x3", "x4") else machine + "-keys"
touch = "gslx680" if machine == "eego_a4" else "gt911"
sock = f"/tmp/eink-qemu-{os.getpid()}.sock"
if not os.path.exists(sd):
    subprocess.run([sys.executable, os.path.join(here, "mksd.py"), sd], check=True)
subprocess.run(["cp", img, img + ".run"], check=True)
icount_shift = 2 if machine == "picco" else 0
machine_args = machine
panel = os.environ.get("X4PANEL", "")
if machine in ("x4", "x4pro", "sticky") and panel:
    machine_args += ",panel=" + panel
console = os.environ.get("X4CONSOLE") or ("uart0" if machine == "sticky" else "usb")
if console not in ("usb", "uart0"):
    sys.exit("X4CONSOLE must be usb or uart0")
extra = ["-serial", "chardev:cdc"] if console == "uart0" else [
    "-serial", "null", "-global", "driver=misc.esp32s3.usb_serial_jtag,property=chardev,value=cdc"]
turbo = os.environ.get("X4TURBO") == "1"
if turbo:
    extra.extend(subprocess.check_output(["sh", os.path.join(here, "turbo-args.sh"), machine, panel],
                                         text=True).splitlines())
overrides = os.environ.get("QEMU_EXTRA", "").split()
if machine == "eego_a4":
    machine_args, mapping = launch_options(img + ".run", overrides)
    if mapping:
        extra.extend(["-global", f"gslx680.touch-map={mapping}"])
sleep = "off" if turbo else "on"
p = subprocess.Popen([qemu, "-machine", machine_args,
                      "-icount", f"shift={icount_shift},sleep={sleep}",
                      "-display", "none",
                      "-drive", f"file={img}.run,if=mtd,format=raw", "-drive", f"file={sd},if=sd,format=raw",
                      "-chardev", f"file,id=cdc,path={log}",
                      "-monitor", f"unix:{sock},server,nowait"] + extra + overrides,
                     stdout=subprocess.DEVNULL, stderr=sys.stderr)
for _ in range(50):
    if os.path.exists(sock):
        break
    time.sleep(0.1)
s = socket.socket(socket.AF_UNIX)
s.connect(sock)
s.settimeout(0.3)

def hmp(cmd):
    if cmd is not None:
        s.sendall(cmd.encode() + b"\n")
    out = b""
    try:
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
            # Waiting for a timeout here adds 300 ms to every key or touch hold.
            if out.endswith(b"\n(qemu) "):
                break
    except socket.timeout:
        pass
    # HMP echoes the line with terminal escapes; keep only the reply lines.
    lines = out.decode(errors="replace").replace("\r", "").split("\n")
    return "\n".join(l for l in lines[1:] if not l.startswith("(qemu)")).strip()

hmp(None)  # Consume the greeting and prompt without issuing a command.
try:
    for step in steps:
        kind, _, arg = step.partition(":")
        if kind == "wait":
            time.sleep(float(arg))
        elif kind == "press":
            key, _, ms = arg.partition(":")
            target = touch if key == "home" and machine in ("x4pro", "eego_a4") else keys
            hmp(f"qom-set /machine/{target} {key} true")
            time.sleep(int(ms or 150) / 1000)
            hmp(f"qom-set /machine/{target} {key} false")
        elif kind == "touch":
            xy, _, ms = arg.partition(":")
            x, y = map(int, xy.split(","))
            hmp(f"qom-set /machine/{touch} touch {x},{y}")
            time.sleep(int(ms or 150) / 1000)
            hmp(f"qom-set /machine/{touch} touch up")
        elif kind == "shot":
            print(hmp(f"screendump {os.path.abspath(arg)} -f png panel") or f"shot {arg}")
        elif kind == "hmp":
            print(hmp(arg))
        else:
            sys.exit(f"unknown step {step}")
finally:
    p.kill()
    os.unlink(sock)
