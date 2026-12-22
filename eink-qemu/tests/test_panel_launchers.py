"""Exercise launchers with a recording executable instead of a firmware VM."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[2]


class PanelLaunchers(unittest.TestCase):
    def test_native_and_node_preserve_machine_routing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in ('eink-qemu/run.sh', 'eink-qemu/turbo-args.sh',
                             'eink-qemu/touchmap.py', 'eink-qemu/mkflash.py', 'eink-qemu/mknvs.py',
                             'eink-qemu/profiles/crosspoint.json', 'eink-qemu/profiles/seeed.json',
                             'eink-qemu/profiles/x4c.json', 'eink-qemu/profiles/xteink-stock.json',
                             'eink-qemu/wasm/run-node.sh'):
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / relative, target)
            (root / 'build').mkdir()
            recorder = root / 'build/qemu-system-xtensa'
            recorder.write_text('#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n')
            recorder.chmod(0o755)
            shutil.copyfile(recorder, root / 'build/qemu-system-riscv32')
            (root / 'build/qemu-system-riscv32').chmod(0o755)
            flash, sd = root / 'flash.bin', root / 'sd.img'
            sd.touch()
            for launcher in ('run.sh', 'wasm/run-node.sh'):
                for machine, chip in (('x4pro', 9), ('x4c', 9), ('x3', 5), ('x4', 5)):
                    flash.write_bytes(bytes(12) + bytes([chip]))
                    with flash.open('ab') as f:
                        f.truncate(16 << 20)
                    for panel in ('', 'uc8179', 'uc8279-68', 'ssd1677'):
                        if panel == 'ssd1677' and machine != 'x4c':
                            continue
                        with self.subTest(launcher=launcher, machine=machine, panel=panel):
                            env = {k: v for k, v in os.environ.items()
                                   if not k.startswith('X4')}
                            env.update(X4MACHINE=machine, NODE=str(recorder), X4PANEL=panel,
                                       X4TURBO='1', TURBO='1')
                            result = subprocess.run(['bash', str(root / 'eink-qemu' / launcher),
                                                     str(flash), str(sd)], env=env,
                                                    capture_output=True, text=True, check=True)
                            args = json.loads(result.stdout)
                            expected = f'{machine},panel={panel}' if panel and machine in ('x4', 'x4pro', 'x4c') else machine
                            self.assertEqual(args[args.index('-machine') + 1], expected)
                            self.assertIn('shift=0,sleep=off', args)
                            if machine == 'x4c':
                                self.assertIn('dwc_sdmmc.timing=off', args)
                                self.assertEqual('ssd1677.busy-ms=1' in args, panel == 'ssd1677')
                            if machine in ('x4pro', 'x4c') and panel != 'ssd1677' or (machine == 'x4' and panel):
                                self.assertIn('uc8179.pon-ms=1', args)
                                self.assertIn('uc8179.pof-ms=1', args)

    def test_generic_output_keeps_c3_crosspoint_board_consistent(self):
        from importlib import import_module
        app_image = import_module('eink-qemu.tests.test_cli').app_image
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app, flash = root / 'fork x4.bin', root / 'flash.bin'
            app.write_bytes(app_image(5, b'cphw\0dev_det\0'.ljust(16, b'\0')))
            subprocess.run(['python3', ROOT / 'eink-qemu/mkflash.py', app, flash],
                                    check=True, capture_output=True, text=True, timeout=5)
            # The persisted choice replaces a reminder to set X4MACHINE.
            data = flash.read_bytes()
            self.assertNotIn(b'dev_det', data[0x9000:0xe000])
            self.assertEqual(data[0x8c00:0x8c40], b'eink-qemu machine=x4\n'.ljust(64, b'\xff'))

    def test_large_c3_image_is_not_a_sticky(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'eink-qemu'
            (scripts / 'wasm').mkdir(parents=True)
            for name in ('run.sh', 'drive.py', 'mkflash.py', 'mknvs.py', 'touchmap.py', 'wasm/run-node.sh'):
                shutil.copyfile(ROOT / 'eink-qemu' / name, scripts / name)
            shutil.copytree(ROOT / 'eink-qemu/profiles', scripts / 'profiles')
            flash, sd = root / 'x4 dump.bin', root / 'sd.img'
            flash.write_bytes((ROOT / 'eink-qemu/boot/bootloader-esp32c3.bin').read_bytes())
            with flash.open('ab') as f:
                f.truncate(32 << 20)
            sd.touch()
            env = {k: v for k, v in os.environ.items() if not k.startswith('X4')}
            for command in (['sh', scripts / 'run.sh', flash, sd],
                            ['bash', scripts / 'wasm/run-node.sh', flash, sd],
                            ['python3', scripts / 'drive.py', flash, sd, root / 'log']):
                with self.subTest(launcher=command[1].name):
                    result = subprocess.run(command, env=dict(env, NODE='/bin/echo', X4NET='-nic none'),
                                            capture_output=True, text=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(Path(str(flash) + '.run').exists(), 'bad chip reached launch')
                    self.assertRegex(result.stderr, 'C3|16 MiB|x4')

    def test_wrong_chip_record_stops_launch_before_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flash, sd = root / 'flash.bin', root / 'sd.img'
            sd.touch()
            env = {k: v for k, v in os.environ.items() if not k.startswith('X4')}
            scripts = ROOT / 'eink-qemu'
            for chip, board, name in [(5, 'x4pro', 'ESP32-C3'), (9, 'x4', 'ESP32-S3')]:
                with flash.open('wb') as f:
                    f.write(b'\xe9' + bytes(11) + bytes([chip]))
                    f.seek(0x8c00)
                    f.write(f'eink-qemu machine={board}\n'.encode())
                    f.truncate(16 << 20)
                for cmd in (['sh', scripts / 'run.sh', flash, sd],
                            ['bash', scripts / 'wasm/run-node.sh', flash, sd],
                            ['python3', scripts / 'drive.py', flash, sd, root / 'log']):
                    with self.subTest(machine=board, launcher=cmd[1].name):
                        result = subprocess.run(cmd, env=dict(env, NODE='/bin/echo', X4NET='-nic none'),
                                                capture_output=True, text=True, timeout=5)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stderr.strip(), f'{board} does not take an {name} image')
                        self.assertFalse(Path(str(flash) + '.run').exists())

    def test_a4_touch_checks_the_active_slot_each_time(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        touchmap = import_module('eink-qemu.touchmap')
        table = mkflash.partition_table(mkflash.BOOT_DIR / 'partitions-eego-a4.csv')
        image = bytearray(b'\xff' * mkflash.FLASH_SIZE)
        image[0x8000:0x8c00] = table
        markers = b'EEGOREADER-A4\0airpage.eegoread.cn\0'
        image[0x10000:0x10000 + len(markers)] = markers
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'flash.bin'
            path.write_bytes(image)
            self.assertEqual(touchmap.inspect_flash(path)[0], 'eego_a4')
            self.assertEqual(touchmap.launch_options(path, []), ('eego_a4,gauge=adc', 'linear'))
            self.assertEqual(touchmap.launch_options(path, ['-machine', 'gauge=cw2015,frontlight=off']),
                             ('eego_a4', 'linear'))
            self.assertEqual(touchmap.launch_options(path, ['-global', 'gslx680.touch-map=fitted']),
                             ('eego_a4,gauge=adc', None))
            struct.pack_into('<I', image, 0xf000, 2)
            struct.pack_into('<I', image, 0xf01c, zlib.crc32(image[0xf000:0xf004], 0xffffffff))
            path.write_bytes(image)
            self.assertEqual(touchmap.inspect_flash(path)[0], 'x4pro')
            self.assertEqual(touchmap.launch_options(path, []), ('eego_a4', None))
            image[0x780000:0x780000 + len(markers)] = markers
            image[0x780050:0x780070] = b'eegoread_firmware'.ljust(32, b'\0')
            path.write_bytes(image)
            self.assertEqual(touchmap.launch_options(path, []), ('eego_a4', 'five-point'))

    def test_a4_and_sticky_native_launchers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'eink-qemu'
            scripts.mkdir()
            for name in ['run.sh', 'drive.py', 'turbo-args.sh', 'mkflash.py', 'mknvs.py', 'touchmap.py']:
                shutil.copyfile(ROOT / 'eink-qemu' / name, scripts / name)
            shutil.copytree(ROOT / 'eink-qemu/profiles', scripts / 'profiles')
            (root / 'build').mkdir()
            recorder = root / 'build/qemu-system-xtensa'
            (scripts / 'wasm').mkdir()
            shutil.copy(ROOT / 'eink-qemu/wasm/run-node.sh', scripts / 'wasm')
            recorder.write_text(r"""#!/usr/bin/env python3
import json, os, socket, sys
args = sys.argv[1:]
if 'SCREEN_TYPE' in os.environ:
    flash = next(a for a in args if ',if=mtd,' in a).split(',')[0][5:].removeprefix('/host')
    assert os.stat(flash).st_mode & 0o200
    with open(flash, 'rb') as image:
        image.seek(0x9078)
        assert image.read(1) == bytes([int(os.environ['SCREEN_TYPE'])])
with open(os.environ['RECORD'], 'w') as log:
    print(json.dumps(args), file=log, flush=True)
    if '-monitor' in args and 'none' in args and '-display' in args and args[args.index('-display') + 1] == 'none':
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(args[args.index('-monitor') + 1].split(',')[0][5:])
        sock.listen()
        stream, _ = sock.accept()
        stream.sendall(b'QEMU monitor\r\n(qemu) ')
        for line in stream.makefile():
            print(line.strip(), file=log, flush=True)
            stream.sendall(line.encode() + b'(qemu) ')
""")
            recorder.chmod(0o755)
            shutil.copy(recorder, root / 'build/qemu-system-riscv32')
            sd = root / 'sd.img'
            sd.touch()
            record = root / 'record'
            flash = root / 'flash.bin'
            env = {k: v for k, v in os.environ.items() if not k.startswith('X4') and k != 'QEMU_EXTRA'}
            env['RECORD'] = str(record)
            for board, chip in [('x4', 5), ('picco', 9), ('eego_a4', 9), ('sticky', 9)]:
                with flash.open('wb') as stream:
                    stream.write(b'\xe9' + bytes(11) + bytes([chip]))
                    stream.seek(0x8c00)
                    stream.write(f'eink-qemu future=1 machine={board} offline=1\n'.encode())
                    stream.truncate((32 if board == 'sticky' else 16) << 20)
                for cmd in [['sh', scripts / 'run.sh', flash, sd],
                            ['python3', scripts / 'drive.py', flash, sd, root / 'log']]:
                    result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10, check=True)
                    self.assertIn('Wi-Fi stays off', result.stderr)
                    args = json.loads(record.read_text().splitlines()[0])
                    self.assertEqual(args[args.index('-machine') + 1], board)
                    self.assertEqual(args[args.index('-nic') + 1], 'none')
                    if board == 'sticky':
                        record.unlink()
                        for request in ({'X4WIFI_MODE': 'nat'}, {'X4BR': 'br0'}):
                            result = subprocess.run(cmd, env=dict(env, **request), capture_output=True, text=True, timeout=10)
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn('Wi-Fi stays off', result.stderr)
                            self.assertFalse(record.exists())

            for setting, expected in [
                ('eego_a4,frontlight=off', 'eego_a4,frontlight=off,gauge=adc'),
                ('eego_a4,gauge=cw2015', 'eego_a4,gauge=cw2015'),
                ('sticky,panel=ssd2677', 'sticky,panel=ssd2677'),
            ]:
                with flash.open('wb') as stream:
                    stream.write(b'\xe9' + bytes(11) + b'\x09\x00EEGOREADER-A4\0airpage.eegoread.cn\0')
                    stream.truncate((32 if setting.startswith('sticky') else 16) << 20)
                for cmd in [['sh', scripts / 'run.sh', flash, sd],
                            ['python3', scripts / 'drive.py', flash, sd, root / 'log'],
                            ['bash', scripts / 'wasm/run-node.sh', flash, sd]]:
                    with self.subTest(setting=setting, launcher=cmd[0]):
                        opts = dict(env, X4MACHINE=setting, X4TURBO='1', TURBO='1', NODE=str(recorder), X4PANEL='ssd1677')
                        subprocess.run(cmd, env=opts, check=True, timeout=10)
                        args = json.loads(record.read_text().splitlines()[0])
                        self.assertEqual(args[args.index('-machine') + 1], expected)
                        self.assertIn('ssd2677.busy-ms=1' if setting.startswith('sticky') else 'gslx680.touch-map=linear', args)

            from importlib import import_module
            mkflash = import_module('eink-qemu.mkflash')
            app_image = import_module('eink-qemu.tests.test_cli').app_image
            app = root / 'x4c.bin'
            app.write_bytes(app_image(9))
            flash.write_bytes(mkflash.make_flash(app))
            flash.chmod(0o444)
            original = hashlib.sha256(flash.read_bytes()).digest()
            work = Path(str(flash) + '.run')
            drive = ['python3', scripts / 'drive.py', flash, sd, root / 'log']
            record.unlink()
            bad = subprocess.run([*drive, 'press:down', 'press:home:1'], env=env, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('no Home key', bad.stderr)
            self.assertFalse(record.exists())
            for cmd in (['sh', scripts / 'run.sh', flash, sd], drive, ['bash', scripts / 'wasm/run-node.sh', flash, sd]):
                for panel, value in [('uc8179', '1'), ('ssd1677', '3')]:
                    with self.subTest(launcher=cmd[1], panel=panel):
                        work.unlink(missing_ok=True)
                        if panel == 'ssd1677':
                            work.touch(mode=0o444)
                        opts = dict(env, X4PANEL=panel, NODE=str(recorder), SCREEN_TYPE=value)
                        subprocess.run(cmd, env=opts, check=True, capture_output=True, timeout=10)
                        self.assertEqual(hashlib.sha256(flash.read_bytes()).digest(), original)
                        self.assertFalse(flash.stat().st_mode & 0o200)

            # The source can point at the only saved copy of the flash.
            flash.unlink()
            flash.symlink_to(work)
            saved = hashlib.sha256(work.read_bytes()).digest()
            for cmd in (['sh', scripts / 'run.sh', flash, sd], drive, ['bash', scripts / 'wasm/run-node.sh', flash, sd]):
                with self.subTest(launcher=cmd[1], source='link'):
                    result = subprocess.run(cmd, env=dict(env, NODE=str(recorder)), capture_output=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(hashlib.sha256(flash.read_bytes()).digest(), saved)

            for board, name, panel in [('eego_a4', 'EEGOREAD_A4_136', 'uc8279c-a4'),
                                       ('sticky', 'reterminal_sticky_1_2_0', 'ssd2677')]:
                flash = root / (name + '.bin')
                env = {k: v for k, v in os.environ.items() if not k.startswith('X4')}
                env.update(RECORD=str(record), X4TURBO='1', X4NET='-nic none')
                if board == 'sticky':
                    env['X4PANEL'] = panel
                key = 'home' if board == 'eego_a4' else 'power'
                for cmd in [['sh', scripts / 'run.sh', flash, sd],
                            ['python3', scripts / 'drive.py', flash, sd, root / 'log', f'press:{key}:1', 'touch:10,20:1']]:
                    with self.subTest(board=board, launcher=cmd[0]):
                        flash.write_bytes(bytes(12) + bytes([9]) + b"EEGOREADER-A4\0airpage.eegoread.cn\0")
                        raw = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
                        self.assertNotEqual(raw.returncode, 0)
                        self.assertIn('mkflash.py', raw.stderr)
                        with flash.open('ab') as f:
                            f.truncate((32 if board == 'sticky' else 16) << 20)
                        subprocess.run(cmd, env=env, check=True, timeout=10)
                        first, *commands = record.read_text().splitlines()
                        args = json.loads(first)
                        machine = 'sticky,panel=ssd2677' if board == 'sticky' else 'eego_a4,gauge=adc'
                        self.assertEqual(args[args.index('-machine') + 1], machine)
                        self.assertEqual(args[args.index('-serial') + 1], 'chardev:cdc' if board == 'sticky' else 'null')
                        self.assertIn('shift=0,sleep=off', args)
                        self.assertEqual('gslx680.touch-map=linear' in args, board == 'eego_a4')
                        self.assertIn('ssi-sd.read-access-us=0', args)
                        self.assertIn(panel + '.busy-ms=1', args)
                        self.assertNotIn('dwc_sdmmc.timing=off', args)
                        if cmd[0] == 'python3':
                            touch = 'gslx680' if board == 'eego_a4' else 'gt911'
                            keys = touch if key == 'home' else 'sticky-keys'
                            self.assertEqual(commands, [
                                f'qom-set /machine/{keys} {key} true',
                                f'qom-set /machine/{keys} {key} false',
                                f'qom-set /machine/{touch} touch 10,20',
                                f'qom-set /machine/{touch} touch up',
                            ])
