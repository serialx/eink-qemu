import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import vm from 'node:vm';
import {test} from 'node:test';

async function boot(machine, panel, turbo = false, wifi = false, touchMap, machineOptions) {
    const listeners = {}, scripts = [];
    const window = {addEventListener: (name, fn) => { listeners[name] = fn; }};
    const parent = {location: {search: ''}, postMessage() {}};
    const context = vm.createContext({window, parent, TextDecoder, URLSearchParams, clearTimeout() {},
        location: {origin: 'http://localhost'},
        document: {querySelector: () => ({}), addEventListener() {},
            createElement: () => ({}), body: {append: script => scripts.push(script.src)}}});
    vm.runInContext(readFileSync(new URL('./runtime.js', import.meta.url), 'utf8'), context);
    await listeners.message({source: parent, origin: 'http://localhost',
        data: {type: 'boot', machine, panel, turbo, wifi, touchMap, machineOptions}});
    return {args: Array.from(window.Module.arguments), scripts, context};
}

test('panel selection reaches QEMU without changing CPU or input machine', async () => {
    for (const machine of ['x3', 'x4', 'x4pro', 'x4c', 'picco']) {
        for (const panel of [undefined, 'uc8179', 'uc8279-68']) {
            const {args, scripts} = await boot(machine, panel);
            const expected = ['x4pro', 'x4c'].includes(machine) ? `${machine},panel=${panel || 'uc8279-68'}` : machine;
            assert.equal(args[args.indexOf('-machine') + 1], expected);
            assert.ok(args.includes(`shift=${machine === 'picco' ? 2 : 0},sleep=on`));
            assert.equal(scripts[0], `qemu-system-${['x3', 'x4'].includes(machine) ? 'riscv32' : 'xtensa'}.js`);
        }
    }
});

test('X4 Classic keeps SDMMC timing overrides with either panel family', async () => {
    for (const panel of ['uc8179', 'uc8279-68', 'ssd1677']) {
        const {args} = await boot('x4c', panel, true);
        assert.ok(args.includes(`x4c,panel=${panel}`));
        assert.ok(args.includes('dwc_sdmmc.timing=off'));
        assert.equal(args.includes('ssd1677.busy-ms=1'), panel === 'ssd1677');
        assert.equal(args.includes('uc8179.pon-ms=1'), panel !== 'ssd1677');
        assert.equal(args.includes('uc8179.ghosting=on'), panel !== 'ssd1677');
    }
});

test('turbo overrides measured panel power and refresh waits', async () => {
    const {args} = await boot('x4pro', 'uc8279-68', true);
    assert.ok(args.includes('dwc_sdmmc.timing=off'));
    for (const name of ['pon-ms', 'pof-ms', 'busy-ms']) assert.ok(args.includes(`uc8179.${name}=1`));
});

test('new pixels on the canvas tell the page; repaints and blank frames do not', async () => {
    const sent = [], timers = [], canvas = {};
    class CanvasRenderingContext2D { putImageData() {} }
    const context = vm.createContext({window: {addEventListener() {}}, TextDecoder, URLSearchParams,
        parent: {location: {search: ''}, postMessage: message => sent.push(message.type === 'screen' ? `screen:${message.blank ? 'blank' : 'drawn'}` : message.type)},
        location: {origin: 'http://localhost'}, CanvasRenderingContext2D, Uint32Array,
        setTimeout: fn => { timers.push(fn); return timers.length; }, clearTimeout: id => { if (id) timers[id - 1] = () => {}; },
        document: {querySelector: () => canvas, addEventListener() {}, createElement: () => ({}), body: {append() {}}}});
    vm.runInContext(readFileSync(new URL('./runtime.js', import.meta.url), 'utf8'), context);
    const ctx = Object.assign(new CanvasRenderingContext2D(), {canvas});
    const frame = (fill, ink = fill) => { const data = new Uint8ClampedArray(64).fill(fill); data.fill(ink, 0, 4); return {data}; };
    const flush = () => timers.splice(0).forEach(fn => fn());
    const screens = () => sent.filter(type => type === 'screen:drawn').length;
    ctx.putImageData(frame(255), 0, 0); flush();
    assert.equal(screens(), 0, 'the blank panel before the firmware draws');
    ctx.putImageData(frame(255, 0), 0, 0); flush();
    ctx.putImageData(frame(255, 0), 0, 0); flush();
    assert.equal(screens(), 1);
    // Another canvas is not the panel.
    CanvasRenderingContext2D.prototype.putImageData.call({canvas: {}}, frame(255, 7), 0, 0); flush();
    ctx.putImageData(frame(0), 0, 0); flush();
    ctx.putImageData(frame(255, 9), 0, 0); flush();
    assert.equal(screens(), 2);
    // A blank frame is said at once and cancels a drawn notice still pending.
    sent.length = 0;
    ctx.putImageData(frame(255, 1), 0, 0);
    ctx.putImageData(frame(0), 0, 0); flush();
    assert.deepEqual(sent.filter(t => t.startsWith('screen')), ['screen:blank']);
    // A new boot forgets the last frame: its first draw counts even when it
    // repeats the last boot's image.
    ctx.putImageData(frame(255, 5), 0, 0); flush();
    const drawn = screens();
    ctx.putImageData(frame(255, 5), 0, 0); flush();
    assert.equal(screens(), drawn);
    context.output('ESP-ROM:esp32s3-20210327');
    ctx.putImageData(frame(255, 5), 0, 0); flush();
    assert.equal(screens(), drawn + 1);
});

test('turbo SPI card timings go only to the boards with an SPI card', async () => {
    for (const machine of ['x3', 'x4', 'x4pro', 'x4c', 'picco']) {
        const {args} = await boot(machine, undefined, true);
        assert.equal(args.includes('ssi-sd.read-access-us=0'), machine === 'x3' || machine === 'x4', machine);
    }
});

test('Wi-Fi off keeps the radio with no access points', async () => {
    const {args} = await boot('x3', undefined, false, false);
    assert.equal(args[args.indexOf('-nic') + 1], 'hubport,hubid=0,model=esp32_wifi');
    assert.ok(args.includes('esp32_wifi.access-points=off'));
});

test('A4 and Sticky use SPI storage and preserve guest press durations in turbo', async () => {
    for (const [machine, panel] of [['eego_a4'], ['sticky'], ['sticky', 'ssd2677']]) {
        const {args, scripts} = await boot(machine, panel, true);
        assert.equal(scripts[0], 'qemu-system-xtensa.js');
        assert.ok(args.includes('shift=0,sleep=on'));
        assert.ok(args.includes('ssi-sd.read-access-us=0'));
        assert.ok(!args.includes('dwc_sdmmc.timing=off'));
        const sticky = machine === 'sticky';
        assert.equal(args[args.indexOf('-serial') + 1], sticky ? 'chardev:cdc' : 'null');
        assert.equal(args.some(arg => arg.includes('usb_serial_jtag')), !sticky);
        assert.equal(args[args.indexOf('-machine') + 1], sticky ? `sticky,panel=${panel ?? 'ssd1677'}` : machine);
        assert.ok(args.includes(`${sticky ? panel ?? 'ssd1677' : 'uc8279c-a4'}.busy-ms=1`));
        assert.deepEqual(args.filter(arg => arg.includes('.ghosting=')), sticky ? [] : ['uc8279c-a4.ghosting=on']);
    }
});

test('A4 Home press and release reach the GSLX680 once per edge', async () => {
    const {context} = await boot('eego_a4');
    context.Module = context.window.Module;
    context.Module.FS = {lookupPath: () => ({node: {}})};
    context.TextEncoder = TextEncoder;
    context.homeKey(true);
    context.homeKey(true);
    context.homeKey(false);
    const commands = vm.runInContext('new TextDecoder().decode(Uint8Array.from(monitorInput))', context);
    assert.equal(commands, 'qom-set /machine/gslx680 home true\nqom-set /machine/gslx680 home false\n');
});

test('Node auto-detects S3 filenames, routes UART0 and sends the selected turbo panel', t => {
    const dir = mkdtempSync(join(tmpdir(), 'node-board-'));
    t.after(() => rmSync(dir, {recursive: true, force: true}));
    const launcher = fileURLToPath(new URL('../run-node.sh', import.meta.url));
    const sd = join(dir, 'sd.img');
    writeFileSync(sd, '');
    for (const [name, board, panel] of [['EEGOREAD_A4_136.bin', 'eego_a4', 'uc8279c-a4'],
        ['crosspoint-2.1.0-sticky.bin', 'sticky,panel=ssd2677', 'ssd2677']]) {
        const file = join(dir, name);
        const header = Buffer.alloc(board === 'eego_a4' ? 16 << 20 : 32 << 20);
        header[0] = 0xe9;
        header[12] = 9;
        writeFileSync(file, header);
        const env = {...process.env, NODE: '/bin/echo', TURBO: '1', X4MACHINE: '',
            X4PANEL: panel === 'ssd2677' ? panel : ''};
        const args = execFileSync('bash', [launcher, file, sd], {env, encoding: 'utf8', timeout: 5000}).trim().split(' ');
        assert.equal(args[args.indexOf('-machine') + 1], board);
        assert.equal(args[args.indexOf('-serial') + 1], board === 'eego_a4' ? 'null' : 'chardev:cdc');
        assert.ok(args.includes(`${panel}.busy-ms=1`));
        assert.ok(args.includes('ssi-sd.read-access-us=0'));
        if (board === 'eego_a4') {
            const data = header;
            data.fill(0xff, 24);
            data.writeUInt32LE(0x100050aa, 0x8000);
            data.writeUInt32LE(0x10000, 0x8004);
            data.writeUInt32LE(0x770000, 0x8008);
            data.write('EEGOREADER-A4\0airpage.eegoread.cn\0', 0x10200);
            writeFileSync(file, data);
            const run = extra => execFileSync('bash', [launcher, file, sd, ...extra],
                {env, encoding: 'utf8', timeout: 5000});
            const china = run([]);
            assert.match(china, /-machine eego_a4,gauge=adc /);
            assert.match(china, /gslx680\.touch-map=linear/);
            const manualTouch = run(['-global', 'gslx680.touch-map=fitted']);
            assert.doesNotMatch(manualTouch, /gslx680\.touch-map=linear/);
            assert.match(manualTouch, /-machine eego_a4,gauge=adc /);
            assert.doesNotMatch(run(['-machine', 'gauge=cw2015']), /gauge=adc/);
            data.write('eegoread_firmware\0', 0x10050);
            writeFileSync(file, data);
            const globalA4 = run([]);
            assert.match(globalA4, /-machine eego_a4 /);
            assert.match(globalA4, /gslx680\.touch-map=five-point/);
        }
    }
});

test('only regional A4 builds override the default fitted touch map', async () => {
    for (const [machine, map] of [['eego_a4', 'linear'], ['eego_a4', 'five-point'],
        ['eego_a4', undefined], ['eego_a4', 'fitted'], ['sticky', 'linear']]) {
        const {args} = await boot(machine, undefined, false, false, map);
        const override = machine === 'eego_a4' && map && map !== 'fitted';
        assert.deepEqual(args.filter(a => a.includes('gslx680.touch-map=')), override ? [`gslx680.touch-map=${map}`] : []);
    }
});

test('the China profile selects the ADC A4 without affecting global or other boards', async () => {
    for (const [machine, region, expected] of [['eego_a4', 'china', 'eego_a4,gauge=adc'],
        ['eego_a4', 'global', 'eego_a4'], ['sticky', 'china', 'sticky,panel=ssd1677']]) {
        const profile = JSON.parse(readFileSync(new URL(`../../profiles/eego-${region}.json`, import.meta.url)));
        const {args} = await boot(machine, undefined, false, false, profile.touch_map, profile.machine_options);
        assert.equal(args[args.indexOf('-machine') + 1], expected);
    }
});

test('Node reads the image record before filename hints and refuses explicit Wi-Fi', t => {
    const dir = mkdtempSync(join(tmpdir(), 'node-record-'));
    t.after(() => rmSync(dir, {recursive: true, force: true}));
    const launcher = fileURLToPath(new URL('../run-node.sh', import.meta.url));
    const file = join(dir, 'x3.bin'), sd = join(dir, 'sd.img');
    const env = {...process.env, NODE: '/bin/echo', X4MACHINE: '', X4PANEL: '', WIFI_ASSETS: ''};
    const data = Buffer.alloc(16 << 20, 0xff);
    data[0] = 0xe9;
    data.writeUInt16LE(5, 12);
    data.write('eink-qemu future=x machine=x4\n', 0x8c00);
    writeFileSync(file, data);
    writeFileSync(sd, '');
    const run = extra => execFileSync('bash', [launcher, file, sd], {
        env: {...env, ...extra}, encoding: 'utf8', timeout: 5000, stdio: 'pipe',
    });
    assert.match(run({}), /-machine x4 /);
    assert.match(run({X4MACHINE: 'x3'}), /-machine x3 /);
    const sticky = Buffer.alloc(32 << 20, 0xff);
    sticky[0] = 0xe9;
    sticky.writeUInt16LE(9, 12);
    sticky.write('eink-qemu machine=sticky offline=1\n', 0x8c00);
    writeFileSync(file, sticky);
    assert.match(run({}), /-nic none/);
    assert.throws(() => run({WIFI_ASSETS: 'fixtures'}), /made-up Seeed/);
    assert.throws(() => run({X4WIFI_MODE: 'nat'}), /made-up Seeed/);
    const tooBig = Buffer.alloc(32 << 20);
    tooBig[0] = 0xe9;
    tooBig[12] = 5;
    writeFileSync(file, tooBig);
    assert.throws(() => run({}), /ESP32-C3 flash cannot exceed 16 MiB/);
    tooBig[12] = 9;
    writeFileSync(file, tooBig);
    assert.throws(() => run({X4MACHINE: 'x4pro'}), /complete flash image/);
});
