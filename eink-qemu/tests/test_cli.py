"""The command-line tool and the QEMU hooks it uses.

Build QEMU and the tool first (cargo build -p eink-qemu-cli in
eink-qemu/desktop), then run:
    python3 -m unittest eink-qemu.tests.test_cli
EINK_QEMU_TEST_FIRMWARE=<CrossPoint X3 build dir or .bin> adds a full run;
EINK_QEMU_TEST_STOCK_FLASH=<a stock Xteink X4 Pro 16 MiB dump> adds a run of
firmware eink-qemu has no CrossPoint knowledge for.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CLI = Path(os.environ.get('EINK_QEMU_CLI', ROOT / 'eink-qemu/desktop/target/debug/eink-qemu'))
RISCV = ROOT / 'build/qemu-system-riscv32'
XTENSA = ROOT / 'build/qemu-system-xtensa'
FIRMWARE = os.environ.get('EINK_QEMU_TEST_FIRMWARE')
STOCK = os.environ.get('EINK_QEMU_TEST_STOCK_FLASH')


def app_image(chip, data=bytes(range(1, 17))):
    """A minimal valid ESP app: one data segment and its checksum."""
    image = bytearray(24)
    image[0], image[1] = 0xE9, 1
    image[12:14] = chip.to_bytes(2, 'little')
    image += (0x3FC80000).to_bytes(4, 'little') + len(data).to_bytes(4, 'little') + data
    checksum = 0xEF
    for b in data:
        checksum ^= b
    image += bytes(63 - len(image)) + bytes([checksum])
    return bytes(image)


def write_epub(path):
    """A one-chapter EPUB with an SVG image, which CrossPoint cannot decode (an [ERR] line)."""
    import zipfile
    files = {
        'META-INF/container.xml': '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                                  '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        'OEBPS/content.opf': '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
                             '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test Book</dc:title><dc:identifier id="id">eink-qemu-test</dc:identifier>'
                             '<dc:language>en</dc:language></metadata><manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                             '<item id="img" href="cover.svg" media-type="image/svg+xml"/><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest>'
                             '<spine toc="ncx"><itemref idref="c1"/></spine></package>',
        'OEBPS/toc.ncx': '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/><docTitle><text>Test Book</text></docTitle>'
                         '<navMap><navPoint id="n1" playOrder="1"><navLabel><text>One</text></navLabel><content src="c1.xhtml"/></navPoint></navMap></ncx>',
        'OEBPS/cover.svg': '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>',
        'OEBPS/c1.xhtml': '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>One</title></head><body><h1>One</h1>'
                          '<img src="cover.svg" alt="cover"/>' + ''.join(f'<p>Paragraph {i} of a short test chapter, long enough to fill a few pages.</p>' for i in range(120)) +
                          '</body></html>',
    }
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        for name, text in files.items():
            z.writestr(name, text, compress_type=zipfile.ZIP_DEFLATED)


def cli(*args, **kwargs):
    return subprocess.run([str(CLI), *args], capture_output=True, text=True, **kwargs)


def records(stdout):
    return [json.loads(line) for line in stdout.splitlines() if line.startswith('{')]


def qmp(binary, machine, commands, extra=()):
    script = '{"execute":"qmp_capabilities"}\n' + ''.join(json.dumps(c) + '\n' for c in commands) + '{"execute":"quit"}\n'
    out = subprocess.run([str(binary), '-machine', machine, '-display', 'none', '-serial', 'null',
                          '-object', 'guest-clock,id=clock', '-qmp', 'stdio', *extra],
                         input=script, capture_output=True, text=True, timeout=30).stdout
    return [json.loads(line) for line in out.splitlines() if '"return"' in line or '"error"' in line]


@unittest.skipUnless(CLI.exists(), 'build the tool: cargo build -p eink-qemu-cli in eink-qemu/desktop')
class Cli(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.tmp = Path(self.dir.name)

    def test_x4pro_rejects_ssd1677(self):
        app = self.tmp / 'app.bin'
        app.write_bytes(app_image(9))
        result = cli('run', str(app), '--machine', 'x4pro', '--panel', 'ssd1677',
                     '--out', str(self.tmp / 'run'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--panel ssd1677 requires x4, x4c or sticky', result.stdout)

    def test_flash_matches_mkflash(self):
        sys.path.insert(0, str(ROOT))
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        out = self.tmp / 'flash.bin'
        for chip, board in [(5, 'x3'), (5, 'x4'), (9, 'x4pro'), (9, 'x4c'), (9, 'picco'), (9, 'eego_a4'), (9, 'sticky')]:
            with self.subTest(board=board):
                build = self.tmp / board
                build.mkdir()
                app = build / f'app-{board}.bin'
                app.write_bytes(app_image(chip))
                flash = mkflash.make_flash(app)
                self.assertEqual(len(flash), (32 if board == 'sticky' else 16) << 20)
                offset = 0xe0000 if board == 'picco' else 0x10000
                self.assertEqual(flash[offset:offset + 64], app.read_bytes())
                if board == 'eego_a4':
                    self.assertEqual(flash[0xe000:0xe004], (1).to_bytes(4, 'little'))
                    self.assertEqual(flash[0xe01c:0xe020], bytes.fromhex('9a984347'))
                    self.assertEqual(flash[0xf000:0xf004], bytes(4))
                (build / 'bootloader.bin').write_bytes(flash[:0x8000])
                (build / 'partitions.bin').write_bytes(flash[0x8000:0x8c00])
                merged = self.tmp / f'merged-{board}.bin'
                merged.write_bytes(flash[:offset + 64])
                dump = self.tmp / f'dump-{board}.bin'
                dump.write_bytes(flash)
                for source in (app, build, merged, dump):
                    result = cli('flash', str(source), str(out))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f'for {board},', result.stdout)
                    self.assertEqual(out.read_bytes(), flash)
                    self.assertEqual(mkflash.make_flash(source), flash)

    def test_classic_panel_in_saved_flash(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        mknvs = import_module('eink-qemu.mknvs')
        app, dump, out = (self.tmp / name for name in ('x4c.bin', 'flash.bin', 'out.bin'))
        app.write_bytes(app_image(9))
        flash = bytearray(mkflash.make_flash(app))
        def page(value):
            return mknvs.image(4096, 'hw_calib', {'screenType': value})
        self.assertEqual(flash[0x9000:0xa000], page(2))
        for before, after in [
            (b'\xff' * 4096, page(3)), (page(1), page(3)),
            (mknvs.image(4096, 'other', {'screenType': 1}), None),
            (mknvs.image(4096, 'hw_calib', {'other': 1}), None),
        ]:
            flash[0x9000:0xa000] = before
            dump.write_bytes(flash)
            result = cli('flash', str(dump), str(out), '--panel', 'ssd1677')
            self.assertEqual(result.returncode, 0, result.stderr)
            flash[0x9000:0xa000] = after or before
            self.assertEqual(out.read_bytes(), flash)
            self.assertEqual(mkflash.make_flash(dump, panel='ssd1677'), flash)

        saved = import_module('eink-qemu.tests.classic_nvs').saved
        flash[0x8000:0xe000] = saved(1)
        dump.write_bytes(flash)
        result = cli('flash', str(dump), str(out), '--machine', 'x4c', '--panel', 'ssd1677')
        self.assertEqual(result.returncode, 0, result.stderr)
        flash[0x8000:0xe000] = saved(3)
        self.assertEqual(out.read_bytes(), flash)
        self.assertEqual(mkflash.make_flash(dump, machine='x4c', panel='ssd1677'), flash)

    def assert_incomplete(self, source):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        with self.assertRaisesRegex(ValueError, 'incomplete.*Download it again'):
            mkflash.make_flash(source)
        result = cli('flash', str(source), str(self.tmp / 'out.bin'))
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, 'incomplete.*Download it again')

    def test_explicit_machine_warns_only_on_conflicting_filename(self):
        out = self.tmp / 'out.bin'
        for chip, name, board, hint in [
            (9, 'crosspoint-2.1.0-eego_a4', 'sticky', 'eego_a4'),
            (9, 'reterminal_sticky_1_2_0', 'eego_a4', 'sticky'),
            (5, 'X3', 'x4', 'x3'), (9, 'firmware', 'picco', None), (9, 'picco', 'picco', None),
        ]:
            source = self.tmp / (name + '.bin')
            source.write_bytes(app_image(chip))
            for cmd in ([CLI, 'flash'], [sys.executable, ROOT / 'eink-qemu/mkflash.py']):
                result = subprocess.run([*cmd, source, out, '--machine', board], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(out.stat().st_size, (32 if board == 'sticky' else 16) << 20)
                if hint:
                    self.assertIn(f'suggests {hint}, using --machine {board}', result.stderr)
                else:
                    self.assertNotIn('suggests', result.stderr)
        source = self.tmp / 'crosspoint-2.1.0-eego_a4.bin'
        result = cli('run', str(source), '--machine', 'sticky', '--panel', 'uc8179', '--out', str(self.tmp / 'run'))
        self.assertIn('suggests eego_a4, using --machine sticky', result.stderr)

    def test_incomplete_segments_before_padding(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        for chip in (5, 9):
            app = self.tmp / 'app.bin'
            app.write_bytes(app_image(chip))
            image = mkflash.make_flash(app)
            merged = self.tmp / 'merged.bin'
            build = self.tmp / str(chip)
            build.mkdir()
            (build / 'bootloader.bin').write_bytes(image[:0x8000])
            (build / 'partitions.bin').write_bytes(image[0x8000:0x8c00])
            for length in (12, 28, 40):
                short = app_image(chip)[:length]
                app.write_bytes(short)
                self.assert_incomplete(app)
                (build / 'app.bin').write_bytes(short)
                self.assert_incomplete(build)
                for slot in (0x10000, 0x650000):
                    merged.write_bytes(image[:slot] + short)
                    self.assert_incomplete(merged)

    def test_default_boards_match_main(self):
        from importlib import import_module
        import hashlib
        mkflash = import_module('eink-qemu.mkflash')
        # Generated by db5ac71c59 mkflash.py with these two synthetic apps.
        for chip, board, digest in [
            (5, 'x3', '738ce6de2e622c55e3b0287c072c6b3b2d0db7b966283e17ec5c56e61a815b2d'),
            (9, 'x4pro', '164a5c4c63eba29bf5be5838c37ad2fe6807e9ad94535713d3a929f71c4a82e9'),
        ]:
            src, dest = self.tmp / (board + '.bin'), self.tmp / 'flash.bin'
            src.write_bytes(app_image(chip, b'cphw\0dev_det\0'.ljust(16, b'\0')))
            result = cli('flash', str(src), str(dest))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(dest.read_bytes(), mkflash.make_flash(src))
            self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(), digest)

    def test_image_record_round_trip(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        flash, dest = self.tmp / 'flash.bin', self.tmp / 'copy.bin'
        for board in ('x4', 'x4c', 'picco', 'eego_a4', 'sticky'):
            src = self.tmp / (board + '.bin')
            src.write_bytes(app_image(5 if board == 'x4' else 9))
            flash.write_bytes(mkflash.make_flash(src))
            record = b'' if board == 'sticky' else f'eink-qemu machine={board}\n'.encode()
            self.assertEqual(flash.read_bytes()[0x8c00:0x8c40], record.ljust(64, b'\xff'))
            self.assertEqual(mkflash.make_flash(flash), flash.read_bytes())
            result = cli('flash', str(flash), str(dest))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f'dump for {board},', result.stdout)
            self.assertEqual(dest.read_bytes(), flash.read_bytes())

    def test_image_record_unknown_fields_and_manual_override(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        src, dest = self.tmp / 'picco.bin', self.tmp / 'copy.bin'
        src.write_bytes(app_image(9))
        image = bytearray(mkflash.make_flash(src))
        image[0x8c00:0x8c40] = b'eink-qemu extra=y machine=eego_a4 machine=new offline=2\n'.ljust(64, b'\xff')
        src.write_bytes(image)
        self.assertEqual(mkflash.image_record(image), ('eego_a4', False))
        self.assertIn('dump for eego_a4', cli('flash', str(src), str(dest)).stdout)
        for cmd in ([CLI, 'flash'], [sys.executable, ROOT / 'eink-qemu/mkflash.py']):
            result = subprocess.run([*cmd, src, dest, '--machine', 'x4pro'], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('suggests eego_a4, using --machine x4pro', result.stderr)
            self.assertEqual(dest.read_bytes(), image)
        image[0x8c00:0x8c40] = b'eink-qemu machine=eego_a4 offline=1'.ljust(64, b' ')
        src.write_bytes(image)
        self.assertEqual(mkflash.image_record(image), (None, False))
        self.assertIn('dump for picco', cli('flash', str(src), str(dest)).stdout)

    def test_opaque_sticky_dump(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        source = self.tmp / 'eego_a4.bin'
        source.write_bytes(bytes(range(256)) * (0x2000000 // 256))
        out = self.tmp / 'flash.bin'
        result = cli('flash', str(source), str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('dump for sticky', result.stdout)
        self.assertEqual(out.read_bytes(), source.read_bytes())
        self.assertEqual(mkflash.make_flash(source), source.read_bytes())

    def test_sticky_extra_flash(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        app = self.tmp / 'sticky.bin'
        app.write_bytes(app_image(9))
        table = self.tmp / 'custom.csv'
        table.write_text('app,app,factory,0x10000,1M\ndata,data,fat,0x1000000,16M\n')
        out = self.tmp / 'flash.bin'
        result = cli('flash', str(app), str(out), '--partitions', str(table))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out.read_bytes(), mkflash.make_flash(app, partitions=table))
        merged = self.tmp / 'picco.bin'
        merged.write_bytes(out.read_bytes()[:0x1000000] + b'payload')
        result = cli('flash', str(merged), str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('for sticky,', result.stdout)
        self.assertEqual(out.read_bytes(), merged.read_bytes().ljust(32 << 20, b'\xff'))
        self.assertEqual(out.read_bytes(), mkflash.make_flash(merged))
        for board in ('picco', 'eego_a4', 'x4pro'):
            self.assertNotEqual(cli('flash', str(merged), str(out), '--machine', board).returncode, 0)
            with self.assertRaisesRegex(ValueError, '16 MiB'):
                mkflash.make_flash(merged, board)
        with merged.open('ab') as f:
            f.truncate((32 << 20) + 1)
        self.assertNotEqual(cli('flash', str(merged), str(out)).returncode, 0)
        with self.assertRaisesRegex(ValueError, '32 MiB'):
            mkflash.make_flash(merged)

    def test_seeed_first_run(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        source = self.tmp / 'sticky.bin'
        out = self.tmp / 'flash.bin'
        image = bytearray(b'\xff' * 0x90100)
        image[:64] = app_image(9)
        image[0x8000:0x8c00] = mkflash.partition_table(text=(
            'nvs,data,nvs,0x9000,0x7d000\napp0,app,ota_0,0x90000,0x600000\n'))
        image[0x90000:0x90040] = app_image(9)
        image[0x90020:0x90024] = b'\x32\x54\xcd\xab'
        image[0x90030:0x90050] = b'1.2.0'.ljust(32, b'\0')
        image[0x90050:0x90070] = b'reterminal_template'.ljust(32, b'\0')
        for case in ('seed', 'off', 'other', 'occupied', 'reserved'):
            with self.subTest(case=case):
                data = image.copy()
                if case == 'reserved':
                    data[0x8c3f] = 0
                if case == 'other':
                    data[0x90050] = ord('X')
                if case == 'occupied':
                    data[0x85fff] = 0
                source.write_bytes(data)
                result = cli('flash', str(source), str(out), *(['--no-seed'] if case == 'off' else []))
                self.assertEqual(result.returncode, 0, result.stderr)
                actual = out.read_bytes()
                self.assertEqual(actual, mkflash.make_flash(source, seed=case != 'off'))
                if case == 'seed':
                    data[0x8c00:0x8c40] = b'eink-qemu machine=sticky offline=1\n'.ljust(64, b'\xff')
                    denied = cli('run', str(out), '--wifi', '--out', str(self.tmp / 'blocked'))
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn('Wi-Fi stays off', denied.stdout)
                self.assertEqual(actual[:0x9000], data[:0x9000])
                self.assertEqual(actual[0x86000:len(data)], data[0x86000:])
                self.assertEqual(actual[0x9000:0x86000] != data[0x9000:0x86000], case == 'seed')
                self.assertEqual('NVS: Seeed' in result.stdout, case == 'seed')

    def test_inactive_seeed_image_leaves_nvs_erased(self):
        from importlib import import_module
        import struct
        import zlib
        mkflash = import_module('eink-qemu.mkflash')
        image = bytearray(b'\xff' * 0x30100)
        image[:64] = app_image(9)
        image[0x8000:0x8c00] = mkflash.partition_table(text=(
            'nvs,data,nvs,0x9000,0x5000\notadata,data,ota,0xe000,0x2000\n'
            'app0,app,ota_0,0x10000,0x20000\napp1,app,ota_1,0x30000,0x20000\n'))
        desc = bytearray(80)
        struct.pack_into('<I', desc, 0, 0xabcd5432)
        desc[16:21] = b'1.2.0'
        desc[48:67] = b'reterminal_template'
        header = bytearray(app_image(9)[:32])
        struct.pack_into('<I', header, 28, len(desc))
        checksum = 0xef
        for byte in desc:
            checksum ^= byte
        image[0x10000:0x10080] = header + desc + bytes(15) + bytes([checksum])
        image[0x30000:0x30040] = app_image(9)
        struct.pack_into('<I', image, 0xf000, 2)
        struct.pack_into('<II', image, 0xf018, 2, zlib.crc32(image[0xf000:0xf004], 0xffffffff))
        source, out = self.tmp / 'sticky.bin', self.tmp / 'flash.bin'
        source.write_bytes(image)
        result = cli('flash', str(source), str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        for tool, data in [('cli', out.read_bytes()), ('python', mkflash.make_flash(source))]:
            with self.subTest(tool=tool):
                self.assertEqual(data[0x9000:0xe000], image[0x9000:0xe000])

    def test_vendor_images(self):
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        cases = [('EEGO_APP', 'eego_a4'), ('EEGO_FACTORY', 'eego_a4'), ('EEGO_GLOBAL', 'eego_a4'),
                 ('STICKY', 'sticky')]
        if not any(os.environ.get('EINK_QEMU_TEST_' + key) for key, _ in cases):
            self.skipTest('set EINK_QEMU_TEST_EEGO_APP, EEGO_FACTORY, EEGO_GLOBAL or STICKY')
        for key, board in cases:
            with self.subTest(key=key):
                source = os.environ.get('EINK_QEMU_TEST_' + key)
                if not source:
                    continue
                out = self.tmp / 'flash.bin'
                result = cli('flash', source, str(out), '--machine', board)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(out.read_bytes(), mkflash.make_flash(source, board))
                # Both vendor download servers can return uninformative names.
                generic = self.tmp / 'firmware'
                generic.write_bytes(Path(source).read_bytes())
                expected = out.read_bytes()
                out.unlink()
                result = cli('flash', str(generic), str(out))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(out.read_bytes(), expected)
                self.assertEqual(mkflash.make_flash(generic), expected)
                if key in ('EEGO_APP', 'EEGO_FACTORY'):
                    data = Path(source).read_bytes()
                    short = self.tmp / 'short-eego.bin'
                    short.write_bytes(data[:len(data) // 2])
                    self.assert_incomplete(short)
                if key == 'EEGO_FACTORY':
                    self.assertEqual(out.read_bytes()[0x8000:0x8c00],
                                     mkflash.partition_table(mkflash.BOOT_DIR / 'partitions-eego-a4.csv'))

    def test_flash_partitions_and_crosspoint_seed(self):
        sys.path.insert(0, str(ROOT))
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        table = self.tmp / 'partitions.csv'
        table.write_text('nvs, data, nvs, , 24K\nphy_init, data, phy, , 4K\nfactory, app, factory, , 1M\n')
        cases = [(app_image(9), table, None), (app_image(5, b'cphw\0dev_det\0\0\0\0'), None, 'NVS: CrossPoint'),
                 (app_image(5, b'cphw\0dev_det\0\0\0\0'), table, 'NVS: CrossPoint'), (app_image(5), None, None)]
        for i, (data, partitions, note) in enumerate(cases):
            with self.subTest(case=i):
                app = self.tmp / f'app{i}.bin'
                app.write_bytes(data)
                out = self.tmp / 'flash.bin'
                result = cli('flash', str(app), str(out), *(['--partitions', str(partitions)] if partitions else []))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(out.read_bytes(), mkflash.make_flash(app, None, partitions))
                self.assertEqual(note is not None, 'NVS: CrossPoint' in result.stdout, result.stdout)
                self.assertIn('partitions.csv' if partitions else 'Arduino', result.stdout)

    def test_flash_reads_partition_csvs_like_mkflash(self):
        sys.path.insert(0, str(ROOT))
        from importlib import import_module
        mkflash = import_module('eink-qemu.mkflash')
        corpus = import_module('eink-qemu.tests.test_mkflash').CSV_CORPUS
        app = self.tmp / 'app.bin'
        app.write_bytes(app_image(9))
        for i, text in enumerate(corpus):
            with self.subTest(csv=text):
                table = self.tmp / f'table{i}.csv'
                table.write_text(text)
                out = self.tmp / f'flash{i}.bin'
                result = cli('flash', str(app), str(out), '--partitions', str(table))
                try:
                    expected = mkflash.make_flash(app, None, table)
                except ValueError:
                    expected = None
                self.assertEqual(result.returncode == 0, expected is not None, result.stderr)
                if expected is not None:
                    self.assertEqual(out.read_bytes(), expected)

    def test_bad_steps_are_usage_errors(self):
        result = cli('run', str(self.tmp / 'missing.bin'), 'ready', 'wait-logg:x')
        self.assertEqual(result.returncode, 2)
        error = records(result.stdout)[0]
        self.assertEqual(error['stage'], 'usage')
        self.assertIn('wait-log', error['error'])
        result = cli('run', str(self.tmp / 'missing.bin'), 'repeat:2', 'press:down')
        self.assertEqual(result.returncode, 2)
        self.assertIn('no matching `end`', records(result.stdout)[0]['error'])

    def test_bad_limits_and_names_are_usage_errors(self):
        app = self.tmp / 'x3.bin'
        app.write_bytes(app_image(5))
        self.assertEqual(cli('run', str(app), '--timeout', 'NaN', 'ready').returncode, 2)
        self.assertEqual(cli('run', str(app), 'wait:1e300').returncode, 2)
        self.assertEqual(cli('run', str(app), '--crash-pattern', '[', 'ready').returncode, 2)
        result = cli('compare', str(app), str(app), '--names', '..,x', '--out', str(self.tmp / 'c'), 'ready')
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.tmp / 'card.img').exists())

    def test_a_comparison_that_could_not_start_runs_again_into_the_same_out(self):
        out = self.tmp / 'compare'
        args = ('compare', str(self.tmp / 'missing-a'), str(self.tmp / 'missing-b'), '--out', str(out), '--no-frames')
        first = cli(*args)
        self.assertEqual(first.returncode, 3, first.stdout + first.stderr)
        second = cli(*args)
        self.assertEqual(second.returncode, 3, second.stdout + second.stderr)
        self.assertNotIn('already exists', second.stdout + second.stderr)

    def test_truncated_firmware_is_rejected(self):
        app = self.tmp / 'short.bin'
        app.write_bytes(app_image(5)[:40])
        result = cli('run', str(app), '--out', str(self.tmp / 'run'), 'ready')
        self.assertEqual(result.returncode, 3)
        self.assertIn('not a complete ESP application image', records(result.stdout)[0]['error'])

    def test_missing_firmware_is_a_setup_error(self):
        result = cli('run', str(self.tmp / 'missing.bin'), '--out', str(self.tmp / 'run'), 'ready')
        self.assertEqual(result.returncode, 3)
        self.assertIn('does not exist', records(result.stdout)[0]['error'])

    def test_wrong_key_fails_before_boot(self):
        app = self.tmp / 'x3.bin'
        app.write_bytes(app_image(5))
        result = cli('run', str(app), '--out', str(self.tmp / 'run'), '--qemu', str(RISCV.parent), 'press:home')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('back, confirm, left, right, up, down, power', records(result.stdout)[-1]['error'])

    def test_sd_round_trip(self):
        card = self.tmp / 'card.img'
        book = self.tmp / 'book.txt'
        book.write_text('hello')
        self.assertEqual(cli('sd', 'new', str(card)).returncode, 0)
        result = cli('sd', 'put', str(card), str(book), '--to', '/books')
        self.assertEqual(result.returncode, 0, result.stdout)
        listing = json.loads(cli('sd', 'ls', str(card), '/books').stdout)
        self.assertEqual([e['name'] for e in listing['entries']], ['book.txt'])
        back = self.tmp / 'back.txt'
        self.assertEqual(cli('sd', 'get', str(card), '/books/book.txt', str(back)).returncode, 0)
        self.assertEqual(back.read_text(), 'hello')

    @unittest.skipUnless(FIRMWARE, 'set EINK_QEMU_TEST_FIRMWARE to a CrossPoint X3 build or .bin')
    @unittest.skipUnless(RISCV.exists(), 'build qemu-system-riscv32 first')
    def test_run_crosspoint(self):
        out = self.tmp / 'run'
        result = cli('run', FIRMWARE, '--out', str(out), 'ready', 'shot:home', 'heap:home', 'mark:reboot', 'reset', 'ready', timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        steps = [r for r in records(result.stdout) if r['type'] == 'step']
        self.assertEqual([s['step'] for s in steps], ['ready', 'shot', 'heap', 'mark', 'reset', 'ready'])
        self.assertEqual(steps[0]['how'], 'home')
        self.assertGreater(steps[3]['screen_updates'], 0)
        self.assertGreaterEqual(steps[3]['panel_refreshes'], 3)
        metrics = records(result.stdout)[-1]['metrics']
        self.assertIn('crosspoint', metrics)
        self.assertGreater(metrics['panel_refreshes'], steps[3]['panel_refreshes'])
        steps.pop(3)
        self.assertTrue((out / 'shots/home.png').exists())
        self.assertGreater(steps[2]['dram_free'], 0)
        # ready after a reset waits for the new boot.
        self.assertGreater(steps[4]['ms'], 3000)
        self.assertIn('PASS', (out / 'report.html').read_text())
        self.assertTrue(list((out / 'frames').glob('*.png')))

    @unittest.skipUnless(FIRMWARE, 'set EINK_QEMU_TEST_FIRMWARE to a CrossPoint X3 build or .bin')
    @unittest.skipUnless(RISCV.exists(), 'build qemu-system-riscv32 first')
    def test_crosspoint_wakes_into_a_book(self):
        book = self.tmp / 'book.epub'
        write_epub(book)
        out = self.tmp / 'book'
        script = self.tmp / 'book.txt'
        script.write_text('\n'.join([
            'heap-on-log:err=\\[ERR\\]',
            'ready', 'press:confirm', 'wait-screen', 'press:confirm', 'wait-log:Page render',
            'repeat:5:until-log:Page render', 'press:right', 'wait-quiet:1', 'end',
            'wait-quiet:3', 'press:power:600', 'wait-log:Entering deep sleep', 'wait:2', 'press:power',
            # Booting into the book: ready at its first page, and a wait for a line the boot printed warns.
            'ready', 'timeout:3', 'wait-log:Page render',
        ]))
        result = cli('run', FIRMWARE, '--put', str(book), '--out', str(out), '--script', str(script), timeout=400)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        recs = records(result.stdout)
        steps = [r for r in recs if r['type'] == 'step']
        readies = [s for s in steps if s['step'] == 'ready']
        self.assertEqual([r['how'] for r in readies], ['home', 'reader'])
        self.assertEqual(readies[1]['screen'], 'EpubReader')
        self.assertIn('page_fw_ms', readies[1])
        self.assertNotIn('home_fw_ms', readies[1])
        # The first page turn's render: the wait in the loop sees it and ends the loop.
        loop = next(s for s in steps if s['step'] == 'repeat')
        self.assertEqual((loop['passes'], loop['ended']), (1, 'log'))
        self.assertIn('Page render', loop['line'])
        # CrossPoint's [ERR] for the SVG image: counted, and the heaps walked at it.
        walks = [s for s in steps if s['step'] == 'heap' and 'on_log' in s]
        self.assertTrue(walks and all('[ERR]' in w['on_log'] for w in walks), walks)
        self.assertTrue((out / 'heaps/err.json').exists())
        self.assertGreater(records(result.stdout)[-1]['metrics']['log_errors'], 0)
        warnings = [r for r in recs if r['type'] == 'warning']
        self.assertTrue(any('expect-log' in w['warning'] for w in warnings), warnings)
        self.assertIn('expect-log:Page render', steps[-1]['error'])

    @unittest.skipUnless(FIRMWARE, 'set EINK_QEMU_TEST_FIRMWARE to a CrossPoint X3 build or .bin')
    @unittest.skipUnless(RISCV.exists(), 'build qemu-system-riscv32 first')
    def test_until_loops_end_where_their_line_says(self):
        out = self.tmp / 'loops'
        script = self.tmp / 'loops.txt'
        script.write_text('\n'.join([
            'repeat:2', 'heap-on-log:act{i}=Entering activity', 'end',
            'ready', 'timeout:20',
            # A wait that matches the loop's own line ends the loop: the mark after it does not run.
            'repeat:until-log:Entering activity: FileBrowser', 'press:confirm', 'wait-log:Entering activity: FileBrowser', 'mark:skipped-1', 'end',
            'press:back', 'wait-log:Entering activity: Home',
            # The outer loop's line ends the inner loop too.
            'repeat:until-log:Entering activity: FileBrowser', 'repeat:until-log:NEVER_INNER', 'press:confirm', 'wait-log:NEVER_WAIT', 'end',
            'mark:skipped-2', 'end',
            'mark:after',
        ]))
        result = cli('run', FIRMWARE, '--out', str(out), '--no-frames', '--script', str(script), timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        steps = [r for r in records(result.stdout) if r['type'] == 'step']
        marks = [s['name'] for s in steps if s['step'] == 'mark']
        self.assertEqual(marks, ['after'])
        loops = [(s['passes'], s['ended']) for s in steps if s['step'] == 'repeat']
        self.assertEqual(loops, [(1, 'log'), (1, 'outer'), (1, 'log')])
        waits = [s for s in steps if s['step'] == 'wait-log' and 'loop_ended' in s]
        self.assertEqual(len(waits), 2)
        # One watch per pass, named by its pass.
        self.assertTrue((out / 'heaps/act1.json').exists() and (out / 'heaps/act2.json').exists())
        self.assertFalse(any(r['type'] == 'warning' for r in records(result.stdout)))

    @unittest.skipUnless(FIRMWARE, 'set EINK_QEMU_TEST_FIRMWARE to a CrossPoint X3 build or .bin')
    @unittest.skipUnless(RISCV.exists(), 'build qemu-system-riscv32 first')
    def test_an_input_is_not_sent_once_its_loop_line_came(self):
        # The line comes after the reset while the press waits for the firmware to go quiet.
        out = self.tmp / 'pacing'
        result = cli('run', FIRMWARE, '--out', str(out), '--no-frames', '--input-quiet', '3000',
                     'ready', 'repeat:1:until-log:Going to low-power mode', 'reset', 'wait:4', 'press:confirm',
                     'wait-log:Entering activity: FileBrowser', 'end', timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        steps = [r for r in records(result.stdout) if r['type'] == 'step']
        press = next(s for s in steps if s['step'] == 'press')
        self.assertEqual(press.get('sent'), False, press)
        self.assertIn('low-power', press['loop_ended'])
        self.assertNotIn('wait-log', [s['step'] for s in steps])
        self.assertNotIn('Entering activity: FileBrowser', (out / 'log.txt').read_text())

    @unittest.skipUnless(STOCK, 'set EINK_QEMU_TEST_STOCK_FLASH to a stock X4 Pro flash dump')
    @unittest.skipUnless(XTENSA.exists(), 'build qemu-system-xtensa first')
    def test_run_stock_firmware(self):
        out = self.tmp / 'stock'
        result = cli('run', STOCK, '--machine', 'x4pro', '--power-hold', '3000', '--out', str(out),
                     'ready', 'shot:boot', 'heap:boot', timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        steps = [r for r in records(result.stdout) if r['type'] == 'step']
        self.assertEqual(steps[0]['how'], 'screen-quiet')
        self.assertGreater(steps[2]['free'], 0)
        end = records(result.stdout)[-1]
        self.assertNotIn('crosspoint', end['metrics'])
        self.assertGreater(end['metrics']['panel_refreshes'], 0)


class QemuHooks(unittest.TestCase):
    @unittest.skipUnless(RISCV.exists(), 'build qemu-system-riscv32 first')
    def test_guest_clock_and_panel_busy_x3(self):
        replies = qmp(RISCV, 'x3', [
            {'execute': 'qom-get', 'arguments': {'path': '/objects/clock', 'property': 'ns'}},
            {'execute': 'stop'},
            {'execute': 'qom-get', 'arguments': {'path': '/objects/clock', 'property': 'ns'}},
            {'execute': 'qom-get', 'arguments': {'path': '/objects/clock', 'property': 'ns'}},
            {'execute': 'qom-get', 'arguments': {'path': '/machine/peripheral/panel', 'property': 'busy'}},
        ])
        values = [r.get('return') for r in replies]
        self.assertIsInstance(values[1], int)
        self.assertEqual(values[3], values[4], 'the guest clock stops while the VM is stopped')
        self.assertIs(values[5], False)

    @unittest.skipUnless(XTENSA.exists(), 'build qemu-system-xtensa first')
    def test_panel_busy_x4pro_and_picco(self):
        for machine in ['x4pro', 'picco']:
            with self.subTest(machine=machine):
                replies = qmp(XTENSA, machine, [
                    {'execute': 'qom-get', 'arguments': {'path': '/machine/peripheral/panel', 'property': 'busy'}},
                ])
                self.assertIs(replies[1].get('return'), False)

    @unittest.skipUnless(RISCV.exists(), 'build qemu-system-riscv32 first')
    def test_guest_busy_time(self):
        get = {'execute': 'qom-get', 'arguments': {'path': '/objects/clock', 'property': 'busy-ns'}}
        self.assertEqual(qmp(RISCV, 'x3', [get])[1].get('return'), -1, 'without -icount')
        busy = qmp(RISCV, 'x3', [get], extra=['-icount', 'shift=0,sleep=on'])[1].get('return')
        self.assertIsInstance(busy, int)
        self.assertGreaterEqual(busy, 0)

    def test_panel_counters(self):
        for binary, machine in [(RISCV, 'x3'), (RISCV, 'x4'), (XTENSA, 'x4pro'), (XTENSA, 'picco')]:
            if not binary.exists():
                continue
            with self.subTest(machine=machine):
                replies = qmp(binary, machine, [
                    {'execute': 'qom-get', 'arguments': {'path': '/machine/peripheral/panel', 'property': 'refreshes'}},
                    {'execute': 'qom-get', 'arguments': {'path': '/machine/peripheral/panel', 'property': 'refresh-ns'}},
                ])
                self.assertEqual([r.get('return') for r in replies[1:3]], [0, 0])


if __name__ == '__main__':
    unittest.main()
