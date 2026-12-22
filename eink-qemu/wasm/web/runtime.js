/* A fresh iframe owns each Emscripten instance and its pthread workers. */
'use strict';
// Monitor (HMP) traffic uses its own character device, /dev/hmp, so its echo
// and terminal escapes never interleave with the firmware's serial log.
const monitorInput = [];
let monitorOutput = '';
const monitorDecoder = new TextDecoder();
let machineType, homeHeld = false;
// Actions that need the VM stopped (snapshots, SD card operations), FIFO.
// Each one runs on the 'VM status: paused' line of its own 'info status'.
const pauses = [];
let paused = null;
const canvas = document.querySelector('canvas');
// The iframe and workers are discarded on navigation. SDL's unload callback
// cannot finish a guest shutdown here, and its wasm64 string return currently
// trips Emscripten's BigInt-to-string conversion. Saves happen before unload.
window.addEventListener('beforeunload', event => event.stopImmediatePropagation(), {capture: true});
const send = (type, extra = {}) => parent.postMessage({type, ...extra}, location.origin);
// The page decides that firmware without a profile has booted once its
// screen stays quiet, so it hears when the panel shows something new. SDL's
// software renderer presents each frame with putImageData on this canvas; a
// fingerprint of the pixels skips repaints of an unchanged frame. A blank
// frame (one value throughout: the panel before the firmware draws, a
// refresh's flash) is reported at once, so the page drops a quiet-screen
// verdict it was about to reach; a drawn one at most every 100 ms. A new
// boot (reset, or the ROM's banner) forgets the fingerprint, so its first
// draw counts even when it repeats the last boot's image.
let screenPrint = 0, screenTimer = 0;
function screenChanged(blank) {
    if (blank) {
        clearTimeout(screenTimer);
        screenTimer = 0;
        send('screen', {blank: true});
    } else {
        screenTimer ||= setTimeout(() => { screenTimer = 0; send('screen', {blank: false}); }, 100);
    }
}
function newBoot() {
    screenPrint = 0;
    clearTimeout(screenTimer);
    screenTimer = 0;
}
if (typeof CanvasRenderingContext2D === 'function') {
    const putImageData = CanvasRenderingContext2D.prototype.putImageData;
    CanvasRenderingContext2D.prototype.putImageData = function (image, ...rest) {
        if (this.canvas === canvas && image?.data) {
            const words = new Uint32Array(image.data.buffer, image.data.byteOffset, image.data.byteLength >> 2);
            let hash = 2166136261, blank = true;
            for (let i = 0; i < words.length; i++) {
                hash = Math.imul(hash ^ words[i], 16777619);
                blank &&= words[i] === words[0];
            }
            if (hash !== screenPrint) {
                screenPrint = hash;
                screenChanged(blank);
            }
        }
        return putImageData.call(this, image, ...rest);
    };
}
const keyCodes = {ArrowUp: 38, ArrowDown: 40, ArrowLeft: 37, ArrowRight: 39,
    Enter: 13, Backspace: 8, Escape: 27, KeyP: 80, Home: 36};
// Home is a capacitive key on the touch controller, separate from the GPIO buttons.
// Handle both forwarded page controls and keys typed with the canvas focused.
function homeKey(down) {
    if (!['x4pro', 'eego_a4'].includes(machineType) || !window.Module?.FS || homeHeld === down) return;
    homeHeld = down;
    command(`qom-set /machine/${machineType === 'eego_a4' ? 'gslx680' : 'gt911'} home ${down}`);
}
for (const type of ['keydown', 'keyup']) document.addEventListener(type, event => {
    if (!['x4pro', 'eego_a4'].includes(machineType) || event.code !== 'Home' ||
        event.ctrlKey || event.metaKey || event.altKey) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    homeKey(type === 'keydown');
}, {capture: true});
window.addEventListener('blur', () => homeKey(false));
// Keep these overrides in sync with eink-qemu/turbo-args.sh.
function turboProperties(machine, panel) {
    const sdmmc = ['x4pro', 'x4c', 'picco'].includes(machine);
    const controller = machine === 'eego_a4' ? 'uc8279c-a4' : 'uc8179';
    const properties = [
        ...(sdmmc ? [] : ['read-access-us', 'read-seq-access-us', 'read-repeat-us', 'read-next-us',
            'write-busy-us', 'write-random-busy-us', 'write-repeat-busy-us',
            'write-block-busy-us', 'write-stop-busy-us', 'write-stop-decrement-us',
            'write-stop-random-extra-us'].map(name => `ssi-sd.${name}=0`)),
        ...['transaction-overhead-us', 'transaction-overhead-ns', 'buffer-overhead-ns']
            .map(name => `driver=ssi.esp32s3.gpspi,property=${name},value=0`),
        'driver=ssi.esp32s3.gpspi,property=zero-wire-time,value=on',
        ...(sdmmc ? ['dwc_sdmmc.timing=off'] : []),
        'esp32_wifi.rx-frame-us=500',
        ...(machine === 'x3' ?
            [...['frame-us', 'refresh-overhead-us'].map(name => `uc8279.${name}=0`),
                ...['pon-ms', 'pof-ms', 'busy-ms'].map(name => `uc8279.${name}=1`)] :
            machine === 'sticky' || (machine === 'x4c' && panel === 'ssd1677') ? [`${panel}.busy-ms=1`] :
            (machine === 'x4' || machine === 'picco') ? ['ssd1677.busy-ms=1'] :
            [`${controller}.frame-us=1`, ...['pon-ms', 'pof-ms', 'busy-ms'].map(name => `${controller}.${name}=1`)])
    ];
    return properties.flatMap(property => ['-global', property]);
}
function output(line) {
    if (line.startsWith('ESP-ROM:')) newBoot();
    send('log', {line});
}
// Lines the monitor prints: prompts, echo of the page's own commands and
// their answers. Only the 'VM status' answer drives the page; nothing is logged.
function monitorLine(line) {
    if (paused && line.includes('VM status: paused')) {
        const action = paused;
        const resume = action();
        if (resume === 'reset') {
            window.Module?.browserNetwork?.reset();
            command('system_reset\ncont');
        } else if (resume === 'cont') command('cont');
        nextPause();
    }
}
function whilePaused(action) {
    pauses.push(action);
    if (!paused) nextPause();
}
function nextPause() {
    paused = pauses.shift() || null;
    if (paused) command('stop\ninfo status');
}
function snapshot(action) {
    whilePaused(() => {
        if (action === 'stop') Module.browserNetwork?.close();
        const bytes = Module.FS.readFile('/sd.img');
        parent.postMessage({type: 'snapshot', action, bytes}, location.origin, [bytes.buffer]);
        return action === 'stop' ? null : 'cont';
    });
}
// The card image QEMU reads and writes, in place (writeFile(canOwn) adopted it).
function sdBytes() {
    const node = Module.FS.lookupPath('/sd.img').node;
    return node.contents.subarray(0, node.usedBytes);
}
function sdOperation({id, op, args}) {
    whilePaused(() => {
        const reply = {type: 'sd-result', id, ok: true, reset: false};
        const transfer = [];
        try {
            const image = sdBytes();
            reply.result = sdExecute(image, op, args);
            if (reply.result.bytes) {
                // Transfer only a buffer that holds nothing but the file.
                const {bytes} = reply.result;
                if (bytes.buffer === image.buffer || bytes.byteOffset || bytes.byteLength !== bytes.buffer.byteLength) {
                    reply.result.bytes = bytes.slice();
                }
                transfer.push(reply.result.bytes.buffer);
            }
            reply.reset = sdMutates(op);
        } catch (error) {
            reply.ok = false;
            reply.error = {code: error.code || 'EIO', message: error.message};
            // Anything that may have touched a sector needs a remount.
            reply.reset = sdChanged(op, error);
        }
        if (reply.reset) {
            // Save the edited card before the reset lets firmware write again.
            reply.image = Module.FS.readFile('/sd.img');
            transfer.push(reply.image.buffer);
        }
        parent.postMessage(reply, location.origin, transfer);
        return reply.reset ? 'reset' : 'cont';
    });
}
function command(text) {
    monitorInput.push(...new TextEncoder().encode(text + '\n'));
    Module.FS.lookupPath('/dev/hmp').node.notifyListeners?.(1);
}
// Character device behind '-chardev file,path=/dev/hmp,input-path=/dev/hmp'.
// QEMU polls it like any other fd; reads report EAGAIN until a command is queued.
function monitorDevice(FS) {
    const POLLIN = 1, POLLOUT = 4, EAGAIN = 6;
    const device = FS.makedev(64, 0);
    FS.registerDevice(device, {
        // A character device is a stream: never seek, even for O_APPEND writes.
        open(stream) { stream.seekable = false; },
        read(stream, buffer, offset, length) {
            if (!monitorInput.length) throw new FS.ErrnoError(EAGAIN);
            const n = Math.min(length, monitorInput.length);
            buffer.set(monitorInput.splice(0, n), offset);
            return n;
        },
        write(stream, buffer, offset, length) {
            monitorOutput += monitorDecoder.decode(buffer.slice(offset, offset + length), {stream: true});
            const lines = monitorOutput.split('\n');
            monitorOutput = lines.pop();
            lines.forEach(monitorLine);
            return length;
        },
        poll: () => (monitorInput.length ? POLLIN : 0) | POLLOUT
    });
    FS.mkdev('/dev/hmp', device);
}
window.addEventListener('message', async ({source, origin, data}) => {
    if (source !== parent || origin !== location.origin) return;
    if (data.type === 'key') {
        document.dispatchEvent(new KeyboardEvent(data.down ? 'keydown' : 'keyup', {
            key: data.code === 'KeyP' ? 'p' : data.code, code: data.code,
            keyCode: keyCodes[data.code], which: keyCodes[data.code], bubbles: true
        }));
    } else if (data.type === 'reset') {
        newBoot();
        homeKey(false);
        window.Module?.browserNetwork?.reset();
        command('system_reset');
    } else if (data.type === 'download' || data.type === 'stop' || data.type === 'autosave') {
        snapshot(data.type);
    } else if (data.type === 'sd') {
        sdOperation(data);
    } else if (data.type === 'boot') {
        newBoot();
        const {machine, touchMap, panel = machine === 'sticky' ? 'ssd1677' : 'uc8279-68', flash, sd, rom, wifi = true, turbo = false, ghosting = true} = data;
        machineType = machine;
        const machineArgs = [machine];
        if (['x4pro', 'x4c', 'sticky'].includes(machine)) machineArgs.push(`panel=${panel}`);
        if (machine === 'eego_a4') {
            for (const [key, value] of Object.entries(data.machineOptions ?? {})) {
                machineArgs.push(`${key}=${value}`);
            }
        }
        const ink = {x3: 'uc8279', x4pro: 'uc8179', x4c: panel === 'ssd1677' ? null : 'uc8179', eego_a4: 'uc8279c-a4'}[machine];
        // Touch firmware distinguishes taps from long presses in guest time. Keep its
        // interactive clock paced even with faster peripheral timings, or an
        // ordinary host click can become a multi-second guest long press.
        // Explicit benchmark runs can still opt out with ?sleep=off.
        const sleep = (turbo && !['picco', 'sticky', 'eego_a4'].includes(machine)) ||
            new URLSearchParams(parent.location.search).get('sleep') === 'off' ? 'off' : 'on';
        let browserNetwork = null;
        try {
            if (wifi) browserNetwork = await (await import('./browser-network.mjs')).createBrowserNetwork({log: output});
        } catch (error) {
            // Return the card so a failed Wi-Fi startup can be retried without
            // losing a card preserved by Stop in the previous session.
            parent.postMessage({type: 'boot-error', message: String(error), sd}, location.origin, [sd]);
            return;
        }
        window.Module = {
            browserNetwork,
            canvas,
            arguments: ['-L', '/', '-machine', machineArgs.join(','),
                '-accel', 'tcg,tb-size=64',
                '-icount', `shift=${machine === 'picco' ? 2 : 0},sleep=${sleep}`,
                ...(turbo ? turboProperties(machine, panel) : []),
                ...(machine === 'eego_a4' && ['linear', 'five-point'].includes(touchMap) ?
                    ['-global', `gslx680.touch-map=${touchMap}`] : []),
                ...(ink ? ['-global', `${ink}.ghosting=${ghosting ? 'on' : 'off'}`] : []),
                '-drive', 'file=/flash.bin,if=mtd,format=raw,cache.direct=off',
                '-drive', 'file=/sd.img,if=sd,format=raw,cache.direct=off',
                '-chardev', 'stdio,id=cdc', '-parallel', 'none',
                ...(machine === 'sticky' ? ['-serial', 'chardev:cdc'] :
                    ['-serial', 'null', '-global', 'driver=misc.esp32s3.usb_serial_jtag,property=chardev,value=cdc']),
                '-chardev', 'file,id=hmp,path=/dev/hmp,input-path=/dev/hmp,append=on',
                '-mon', 'chardev=hmp,mode=readline', '-display', 'sdl,show-cursor=on',
                // With Wi-Fi off the radio stays, with no access points to find.
                '-nic', wifi ? 'browser,model=esp32_wifi' : 'hubport,hubid=0,model=esp32_wifi',
                ...(wifi ? [] : ['-global', 'esp32_wifi.access-points=off'])],
            print: output, printErr: output,
            onAbort: reason => send('error', {message: String(reason)}),
            onExit: status => send('exit', {status}),
            preRun: [() => {
                monitorDevice(Module.FS);
                Module.FS.writeFile('/flash.bin', new Uint8Array(flash), {canOwn: true});
                Module.FS.writeFile('/sd.img', new Uint8Array(sd), {canOwn: true});
                Module.FS.writeFile((machine === 'x3' || machine === 'x4') ? '/esp32c3-rom.bin' : '/esp32s3_rev0_rom.bin', new Uint8Array(rom));
            }],
            onRuntimeInitialized: () => {
                // Nothing is typed into the firmware's serial port: keep stdin quiet.
                Module.TTY.default_tty_ops.get_char = () => undefined;
                const stdin = Module.FS.getStream(0);
                stdin.stream_ops = {...stdin.stream_ops, poll: () => 0};
                send('running');
                canvas.focus({preventScroll: true});
            }
        };
        const script = document.createElement('script');
        script.src = `qemu-system-${(machine === 'x3' || machine === 'x4') ? 'riscv32' : 'xtensa'}.js`;
        script.onerror = () => send('error', {message: `Could not load the emulator (${script.src.split('/').pop()}). Reload the page to try again.` +
            (['localhost', '127.0.0.1', '[::1]'].includes(location.hostname) ? ' Serving a checkout? Run package-web.sh first.' : '')});
        document.body.append(script);
    }
});
window.addEventListener('error', event => send('error', {message: event.message}));
window.addEventListener('pagehide', () => window.Module?.browserNetwork?.close());
send('ready');

window.addEventListener('unhandledrejection', event => send('error', {message: String(event.reason)}));
