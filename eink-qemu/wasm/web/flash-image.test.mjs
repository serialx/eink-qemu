// node --test eink-qemu/wasm/web/flash-image.test.mjs
import assert from 'node:assert/strict';
import {test} from 'node:test';
import {execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import './flash-image.js';

function merged(chip = 9) {
    const data = new Uint8Array(0x10100).fill(0xff), view = new DataView(data.buffer);
    for (const offset of [0, 0x10000]) {
        data[offset] = 0xe9; data[offset + 1] = 1;
        view.setUint16(offset + 12, chip, true);
        view.setUint32(offset + 28, 16, true);
    }
    view.setUint16(0x8000, 0x50aa, true); data[0x8002] = 0;
    view.setUint32(0x8004, 0x10000, true); view.setUint32(0x8008, 0x7e0000, true);
    data[0x9000] = 42;
    return data;
}
test('merged C3 and S3 images preserve all bytes and gain an erased tail', () => {
    for (const chip of [5, 9]) {
        const input = merged(chip), flash = FlashImage.expandMerged(input);
        assert.equal(flash.length, 0x1000000);
        assert.deepEqual(flash.subarray(0, input.length), input);
        assert.ok(flash.subarray(input.length).every(byte => byte === 255));
    }
});
test('ordinary app images are not identified as merged', () => {
    const data = merged(); data[0x8000] = 0;
    assert.equal(FlashImage.expandMerged(data), null);
    assert.equal(FlashImage.expandMerged(new Uint8Array(24)), null);
});
test('rejects missing applications, wrong chips and truncated tables', () => {
    const data = merged(); data[0x10000] = 0xff;
    assert.throws(() => FlashImage.expandMerged(data), /application/);
    data[0x10000] = 0xe9; data[0x1000c] = 5;
    assert.throws(() => FlashImage.expandMerged(data), /application/);
    assert.throws(() => FlashImage.expandMerged(data.subarray(0, 0x8010)), /Truncated/);
});
test('rejects overlapping and out-of-range partitions', () => {
    const data = merged(), view = new DataView(data.buffer);
    data.set(data.subarray(0x8000, 0x8020), 0x8020);
    assert.throws(() => FlashImage.expandMerged(data), /partition table/);
    data.fill(0xff, 0x8020, 0x8040);
    view.setUint32(0x8008, 0x1000000, true);
    assert.throws(() => FlashImage.expandMerged(data), /partition table/);
});

test('device selection defaults C3 to X3 and validates the chip', () => {
    assert.equal(FlashImage.selectMachine(9, 'auto'), 'x4pro');
    assert.equal(FlashImage.selectMachine(5, 'x3'), 'x3');
    assert.equal(FlashImage.selectMachine(5, 'x4'), 'x4');
    assert.equal(FlashImage.selectMachine(5, 'auto'), 'x3');
    assert.throws(() => FlashImage.selectMachine(9, 'x4'), /conflicts/);
    assert.throws(() => FlashImage.selectMachine(5, 'x4pro'), /conflicts/);
    assert.throws(() => FlashImage.selectMachine(261, 'x4'), /Unsupported/);
    assert.throws(() => FlashImage.selectMachine(9, 'typo'), /Unknown device/);
});

function app(chip = 9, length = 64) {
    const bytes = new Uint8Array(length).fill(0x42);
    bytes[0] = 0xe9;
    bytes[1] = 1;
    new DataView(bytes.buffer).setUint16(12, chip, true);
    new DataView(bytes.buffer).setUint32(28, length - 32, true);
    return bytes;
}
function table(picco = false) {
    const bytes = new Uint8Array(0xc00).fill(0xff), view = new DataView(bytes.buffer);
    const entries = picco ? [
        [1, 2, 0x9000, 0xc000], [1, 0, 0x15000, 0x2000],
        [0, 0, 0x20000, 0xc0000], [0, 0x10, 0xe0000, 0xe70000],
        [1, 0x82, 0xf50000, 0xb0000]
    ] : [[1, 2, 0x9000, 0x5000], [1, 0, 0xe000, 0x2000], [0, 0x10, 0x10000, 0x640000]];
    entries.forEach(([type, subtype, offset, size], i) => {
        const pos = i * 32;
        view.setUint16(pos, 0x50aa, true); bytes[pos + 2] = type; bytes[pos + 3] = subtype;
        if (type === 1 && subtype === 2) bytes.set(new TextEncoder().encode('nvs\0'), pos + 12);
        view.setUint32(pos + 4, offset, true); view.setUint32(pos + 8, size, true);
    });
    return bytes;
}
test('X4 Classic writes only the factory u8 and its checksum on panel changes', () => {
    const profile = JSON.parse(readFileSync(new URL('../../profiles/x4c.json', import.meta.url)));
    const page = value => execFileSync(process.env.PYTHON || 'python3', ['-c',
        'import sys, mknvs; sys.stdout.buffer.write(mknvs.image(4096, "hw_calib", {"screenType": int(sys.argv[1])}))',
        String(value)], {cwd: fileURLToPath(new URL('../../', import.meta.url))});
    const flash = FlashImage.composeApp(app(), {machine: 'x4c', boot: app(), partitions: table()});
    const nvs = flash.subarray(0x9000, 0xa000), seed = page(2);
    for (const [panel, value] of Object.entries(profile.panels)) {
        FlashImage.setFactoryPanel(flash, profile, panel, seed);
        assert.deepEqual(Buffer.from(nvs), page(value));
    }
    nvs[32] &= ~12; // Deleted entry, still holding its old bytes.
    const saved = nvs.slice();
    FlashImage.setFactoryPanel(flash, profile, 'uc8179', seed);
    assert.deepEqual(nvs, saved);

    const dump = value => execFileSync(process.env.PYTHON || 'python3',
        ['-m', 'eink-qemu.tests.classic_nvs', String(value)], {cwd: fileURLToPath(new URL('../../../', import.meta.url))});
    flash.set(dump(1), 0x8000);
    FlashImage.setFactoryPanel(flash, profile, 'ssd1677', seed);
    assert.deepEqual(Buffer.from(flash.subarray(0x8000, 0xe000)), dump(3));
});

test('Picco is an explicit S3 board with its own composition assets', () => {
    assert.equal(FlashImage.selectMachine(9, 'picco'), 'picco');
    assert.throws(() => FlashImage.selectMachine(5, 'picco'), /conflicts/);
    assert.deepEqual(FlashImage.appLayout('picco'), {
        appOffset: 0xe0000, appSize: 0xe70000, otaOffset: 0x15000,
        bootAsset: 'bootloader-esp32s3.bin', partitionAsset: 'partitions-picco.bin',
        partitionTable: 'the stock BOOX Picco partition table'
    });
    assert.equal(FlashImage.appLayout('x3').partitionTable, 'the Arduino-ESP32 16 MB partition table');
    assert.equal(FlashImage.appLayout('x4pro').appOffset, 0x10000);
    assert.throws(() => FlashImage.appLayout('unknown'), /Unknown device/);
});
test('Picco composition selects valid ota_0 and keeps app and recovery bytes intact', () => {
    const bytes = app(9, 0x640001), boot = app(), partitions = table(true);
    const flash = FlashImage.composeApp(bytes, {machine: 'picco', boot, partitions});
    assert.equal(flash.length, 0x1000000);
    assert.deepEqual(flash.subarray(0, boot.length), boot);
    assert.deepEqual(flash.subarray(0x8000, 0x8c00), partitions);
    assert.deepEqual(flash.subarray(0xe0000, 0xe0000 + bytes.length), bytes);
    assert.ok(flash.subarray(0x20000, 0xe0000).every(byte => byte === 255));
    assert.ok(flash.subarray(0x9000, 0x15000).every(byte => byte === 255));
    assert.ok(flash.subarray(0xf50000).every(byte => byte === 255));
    const view = new DataView(flash.buffer);
    assert.equal(view.getUint32(0x15000, true), 1);
    assert.equal(view.getUint32(0x15018, true), 2);
    assert.equal(view.getUint32(0x1501c, true), 0x4743989a);
    assert.ok(flash.subarray(0x15020, 0x17000).every(byte => byte === 255));
});
test('composition validates app capacity and bundled assets', () => {
    const options = {machine: 'picco', boot: app(), partitions: table(true)};
    assert.throws(() => FlashImage.composeApp(app(9, 0xe70001), options), /partition/);
    assert.throws(() => FlashImage.composeApp(app(5), options), /conflicts/);
    assert.throws(() => FlashImage.composeApp(app(), {...options, boot: app(5)}), /boot assets/);
    assert.throws(() => FlashImage.composeApp(app(), {...options, partitions: table()}), /partition/);
});
test('app composition retains existing offsets and boot selection', () => {
    const bytes = app(), options = {machine: 'x4pro', boot: app(), partitions: table()};
    const flash = FlashImage.composeApp(bytes, options);
    assert.deepEqual(flash.subarray(0x10000, 0x10000 + bytes.length), bytes);
    assert.ok(flash.subarray(0xe000, 0x10000).every(byte => byte === 255));
    const xota = FlashImage.composeApp(bytes, {...options, selectOta: true});
    assert.equal(new DataView(xota.buffer).getUint32(0xe018, true), 2);
    const nvs = new Uint8Array(0x5000).fill(0x37);
    const x3 = FlashImage.composeApp(app(5), {machine: 'x3', boot: app(5), partitions: table(), nvs});
    assert.deepEqual(x3.subarray(0x9000, 0xe000), nvs);
});
test('NVS is written only when given, and must fit the table\'s NVS partition', () => {
    const options = {machine: 'x3', boot: app(5), partitions: table()};
    const plain = FlashImage.composeApp(app(5), options);
    assert.ok(plain.subarray(0x9000, 0xe000).every(byte => byte === 255));
    assert.throws(() => FlashImage.composeApp(app(5), {...options, nvs: new Uint8Array(0x4000)}), /partition table/);
    const picco = FlashImage.composeApp(app(), {machine: 'picco', boot: app(), partitions: table(true),
        nvs: new Uint8Array(0xc000).fill(1)});
    assert.equal(picco[0x9000], 1);
});
test('C strings are found only whole, with their terminating NUL', () => {
    const bytes = new TextEncoder().encode('xx\0cphw\0dev_det\0cphwx');
    assert.ok(FlashImage.hasCStrings(bytes, ['cphw', 'dev_det']));
    assert.ok(FlashImage.hasCStrings(bytes, []));
    assert.ok(!FlashImage.hasCStrings(bytes, ['cphwx']));
    assert.ok(!FlashImage.hasCStrings(bytes, ['cphw', 'missing']));
    assert.ok(!FlashImage.hasCStrings(new Uint8Array([0x63, 0x70, 0x68, 0x77]), ['cphw']));
});
test('merged Picco images preserve a populated recovery slot and original OTA selection', () => {
    const bytes = app(), flash = FlashImage.composeApp(bytes, {
        machine: 'picco', boot: app(), partitions: table(true)
    });
    flash.fill(0xff, 0x15000, 0x17000);
    flash.set(bytes, 0x20000);
    flash[0xf50000] = 42;
    const merged = flash.subarray(0, 0xf50001), expanded = FlashImage.expandMerged(merged);
    assert.deepEqual(expanded.subarray(0, merged.length), merged);
    assert.ok(expanded.subarray(merged.length).every(byte => byte === 255));
});

test('EEGOREAD apps use the larger factory OTA slots and Sticky retains Arduino partitions', () => {
    const partitions = table(), boot = app();
    new DataView(partitions.buffer).setUint32(2 * 32 + 8, 0x770000, true);
    const large = app(9, 0x680000);
    const a4 = FlashImage.composeApp(large, {machine: 'eego_a4', boot, partitions});
    assert.equal(FlashImage.appLayout('eego_a4').partitionAsset, 'partitions-eego-a4.bin');
    assert.equal(a4.length, 0x1000000);
    const view = new DataView(a4.buffer);
    assert.equal(view.getUint32(0xe000, true), 1);
    assert.equal(view.getUint32(0xe018, true), 0xffffffff);
    assert.equal(view.getUint32(0xe01c, true), 0x4743989a);
    assert.equal(view.getUint32(0xf000, true), 0);
    assert.deepEqual(a4.subarray(0x10000, 0x10000 + large.length), large);
    assert.throws(() => FlashImage.composeApp(large, {machine: 'sticky', boot, partitions: table()}), /exceeds/);
    const sticky = FlashImage.composeApp(app(), {machine: 'sticky', boot, partitions: table()});
    assert.equal(sticky.length, 0x2000000);
    assert.equal(sticky.at(-1), 255);
    assert.equal(sticky[0x10000], 0xe9);
});

test('Sticky preserves high partitions and data, pads short images and rejects overflow', () => {
    const input = merged();
    assert.equal(FlashImage.expandMerged(input, 'sticky').length, 0x2000000);
    const data = new Uint8Array(0x1000020).fill(255);
    data.set(input);
    const view = new DataView(data.buffer);
    view.setUint16(0x8020, 0x50aa, true);
    data[0x8022] = 1;
    view.setUint32(0x8024, 0x1000000, true);
    view.setUint32(0x8028, 0x1000000, true);
    data[0x1000010] = 42;
    const flash = FlashImage.expandMerged(data);
    assert.equal(flash.length, 0x2000000);
    assert.equal(flash[0x1000010], 42);
    assert.equal(flash.at(-1), 255);
    assert.deepEqual(FlashImage.expandMerged(flash, 'sticky'), flash);
    assert.throws(() => FlashImage.expandMerged(data, 'eego_a4'), /16 MiB/);
    assert.throws(() => FlashImage.expandMerged(merged(5), 'sticky'), /conflicts/);
    view.setUint32(0x8028, 0x1000001, true);
    assert.throws(() => FlashImage.expandMerged(data, 'sticky'), /partition/);
});

test('saved settings require a matching OTA descriptor and a fully erased NVS partition', () => {
    const input = merged(), profile = {
        detect: {project: 'demo', version: '1.0'},
        nvs_seed: {machines: ['sticky']},
    };
    input.set(table(), 0x8000);
    new DataView(input.buffer).setUint32(0x10020, 0xabcd5432, true);
    input.set(new TextEncoder().encode('1.0\0'), 0x10030);
    input.set(new TextEncoder().encode('demo\0'), 0x10050);
    const flash = FlashImage.expandMerged(input, 'sticky');
    const page = (size = input.length) => FlashImage.blankSettingsPage(flash, 'sticky', size, profile);
    assert.equal(page(), null, 'existing NVS byte');
    flash[0x9000] = 0xff;
    assert.equal(page().byteOffset, 0x9000);
    assert.equal(page().length, 4096);
    flash[0x8c3f] = 0;
    assert.equal(page(), null, 'cannot mark the settings offline');
    flash[0x8c3f] = 0xff;
    assert.equal(page(0x2000000), null, 'full dump');
    assert.equal(page(0x1000000), null, 'short full dump');
    flash[0xdfff] = 0;
    assert.equal(page(), null, 'nonempty last page');
    flash[0xdfff] = 0xff;
    profile.detect.version = '1.1';
    assert.equal(page(), null);
    profile.detect.version = '1.0';
    profile.detect.project = 'other';
    assert.equal(page(), null);
});

test('A4 profile follows the active OTA slot, including global firmware', () => {
    const china = JSON.parse(readFileSync(new URL('../../profiles/eego-china.json', import.meta.url)));
    const globalA4 = JSON.parse(readFileSync(new URL('../../profiles/eego-global.json', import.meta.url)));
    const flash = new Uint8Array(0x1000000).fill(0xff), view = new DataView(flash.buffer);
    flash.set(table(), 0x8000);
    flash.set(flash.subarray(0x8040, 0x8060), 0x8060);
    flash[0x8063] = 0x11;
    view.setUint32(0x8064, 0x650000, true);
    const match = () => FlashImage.a4Profile(flash, globalA4, china);
    const markers = new TextEncoder().encode(china.detect.image_strings.join('\0') + '\0');
    flash.set(markers.subarray(0, -1), 0x10200);
    assert.equal(match(), null);
    flash.set(markers, 0x10200);
    assert.equal(match(), china);
    assert.deepEqual(match().machine_options, {gauge: 'adc'});
    view.setUint32(0xf000, 2, true);
    assert.equal(match(), china, 'bad CRC');
    view.setUint32(0xf01c, 0x55f63774, true);
    assert.equal(match(), null, 'updated to the second slot');
    view.setUint32(0xf018, 3, true);
    assert.equal(match(), china, 'rollback');
    view.setUint32(0xf018, 2, true);
    flash.set(markers, 0x650200);
    assert.equal(match(), china);
    flash.set(new TextEncoder().encode('eegoread_firmware\0'), 0x650050);
    assert.equal(match(), globalA4);
    assert.equal(match().machine_options, undefined);
});

test('standalone app downloads need complete headers and every segment payload', () => {
    const data = app(), view = new DataView(data.buffer);
    const options = {machine: 'sticky', boot: app(), partitions: table()};
    data[1] = 2;
    view.setUint32(28, 8, true);
    view.setUint32(44, 16, true);
    assert.equal(FlashImage.appSegments(data).length, 2);
    for (const end of [1, 23, 31, 39, 47, 63]) {
        assert.throws(() => FlashImage.composeApp(data.subarray(0, end), options), /incomplete\. Download it again/);
    }
});

test('check all populated app slots before padding, bounded by the file and each partition', () => {
    const input = merged(), view = new DataView(input.buffer);
    const expand = bytes => FlashImage.expandMerged(bytes, 'eego_a4');
    const incomplete = /incomplete\. Download it again/;
    view.setUint32(0x8008, 0x80, true);
    input.set(input.subarray(0x8000, 0x8020), 0x8020);
    view.setUint32(0x8024, 0x10080, true);
    assert.throws(() => expand(input.subarray(0, 0x1002f)), incomplete);
    assert.doesNotThrow(() => expand(input.subarray(0, 0x10030)));
    assert.doesNotThrow(() => expand(input)); // erased second slot
    input.set(app(), 0x10080);
    for (const end of [1, 23, 31, 63]) {
        assert.throws(() => expand(input.subarray(0, 0x10080 + end)), incomplete);
    }
    assert.doesNotThrow(() => expand(input.subarray(0, 0x100c0)));
    view.setUint32(0x1001c, 0x61, true);
    assert.throws(() => expand(input), incomplete);
});

test('an inactive Seeed image cannot initialize another app’s settings', () => {
    const profile = JSON.parse(readFileSync(new URL('../../profiles/seeed.json', import.meta.url)));
    const input = new Uint8Array(0x650100).fill(0xff), view = new DataView(input.buffer);
    input.set(merged());
    input.set(table(), 0x8000);
    input[0x9000] = 0xff;
    input.set(input.subarray(0x8040, 0x8060), 0x8060);
    input[0x8063] = 0x11;
    view.setUint32(0x8064, 0x650000, true);
    input.set(app(), 0x650000);
    view.setUint32(0x10020, 0xabcd5432, true);
    input.set(new TextEncoder().encode(profile.detect.version + '\0'), 0x10030);
    input.set(new TextEncoder().encode(profile.detect.project + '\0'), 0x10050);
    view.setUint32(0xf000, 2, true);
    view.setUint32(0xf018, 2, true);
    view.setUint32(0xf01c, 0x55f63774, true);
    const flash = FlashImage.expandMerged(input, 'sticky');
    assert.ok(!FlashImage.blankSettingsPage(flash, 'sticky', input.length, profile));
});

test('a damaged partition digest cannot authorize Sticky settings', () => {
    const input = merged();
    const digest = 0x8020;
    input.set([0xeb, 0xeb], digest);
    input.fill(0, digest + 16, digest + 32);
    assert.throws(() => FlashImage.expandMerged(input, 'sticky'), /partition|MD5/i);
});

test('partition MD5 covers exactly the entries before the digest', () => {
    const data = merged();
    data.set(table(), 0x8000);
    const pos = 0x8060;
    data.set([0xeb, 0xeb], pos);
    data.set(createHash('md5').update(data.subarray(0x8000, pos)).digest(), pos + 16);
    assert.doesNotThrow(() => FlashImage.expandMerged(data));
    data[0x800c] ^= 1;
    assert.throws(() => FlashImage.expandMerged(data), /partition table MD5 mismatch/);
});

test('record only non-default boards and keep saved dumps byte-identical', () => {
    for (const machine of ['x3', 'x4', 'x4pro', 'sticky', 'picco', 'eego_a4']) {
        const chip = machine === 'x3' || machine === 'x4' ? 5 : 9;
        const input = merged(chip);
        const flash = FlashImage.expandMerged(input, machine);
        const recorded = ['x4', 'picco', 'eego_a4'].includes(machine);
        const expected = new Uint8Array(64).fill(255);
        if (recorded) expected.set(new TextEncoder().encode(`eink-qemu machine=${machine}\n`));
        assert.deepEqual(flash.subarray(0x8c00, 0x8c40), expected);
        assert.deepEqual(FlashImage.imageRecord(flash), {machine: recorded ? machine : null, offline: false});
        assert.equal(FlashImage.expandMerged(flash), flash);
    }
    const input = merged();
    input[0x8c3f] = 1;
    const flash = FlashImage.expandMerged(input, 'picco');
    assert.deepEqual(flash.subarray(0, input.length), input);
});

test('image record ignores unknown fields and requires a bounded, prefixed line', () => {
    const bytes = new Uint8Array(0x8c50).fill(255);
    const read = text => {
        bytes.fill(255);
        bytes.set(new TextEncoder().encode(text), 0x8c00);
        return FlashImage.imageRecord(bytes);
    };
    const none = {machine: null, offline: false};
    assert.deepEqual(read('eink-qemu machine=other offline=0\n'), none);
    assert.deepEqual(read('eink-qemu machine=sticky default=1 offline=1\n'), {machine: 'sticky', offline: true});
    assert.deepEqual(read('eink-qemu machine=sticky offline=1'.padEnd(64) + '\n'), none);
    assert.deepEqual(read('other machine=sticky offline=1\n'), none);
    assert.deepEqual(read('eink-qemu offline=1\n'), {machine: null, offline: true});
});
