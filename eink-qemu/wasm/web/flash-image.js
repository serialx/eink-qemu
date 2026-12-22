/* Compose board-specific app images and preserve merged ESP flash images.
   App images go into a bundled partition table: Arduino-ESP32's 16 MB
   default (boot/partitions.csv) or the stock Picco or A4 layout. An NVS image
   is written only when the caller passes one (CrossPoint's, firmware.ts). */
'use strict';
globalThis.FlashImage = (() => {
    const chips = {x3: 5, x4: 5, x4pro: 9, x4c: 9, picco: 9, eego_a4: 9, sticky: 9};
    const flashSize = machine => machine === 'sticky' ? 0x2000000 : 0x1000000;
    const recordAt = 0x8c00, recordSize = 64;
    const recordArea = bytes => bytes.subarray(recordAt, recordAt + recordSize);
    function imageRecord(bytes) {
        const record = {machine: null, offline: false};
        const area = recordArea(bytes), end = area.indexOf(10);
        if (end < 0) return record;
        const line = String.fromCharCode(...area.subarray(0, end));
        if (!line.startsWith('eink-qemu ')) return record;
        for (const word of line.slice(10).split(' ')) {
            if (word === 'offline=1') record.offline = true;
            if (word.startsWith('machine=') && Object.hasOwn(chips, word.slice(8))) record.machine = word.slice(8);
        }
        return record;
    }
    function writeRecord(flash, machine, offline = false) {
        const fallback = flash.length > 0x1000000 ? 'sticky' : chips[machine] === 5 ? 'x3' : 'x4pro';
        if (!offline && machine === fallback) return;
        const area = recordArea(flash);
        if (area.length === recordSize && area.every(byte => byte === 0xff)) {
            area.set(new TextEncoder().encode(`eink-qemu machine=${machine}${offline ? ' offline=1' : ''}\n`));
        }
    }
    function selectMachine(chip, selected = 'auto') {
        if (chip !== 5 && chip !== 9) throw new Error(`Unsupported ESP chip ID ${chip}.`);
        if (selected === 'auto') {
            return chip === 5 ? 'x3' : 'x4pro';
        }
        if (!Object.hasOwn(chips, selected)) throw new Error(`Unknown device: ${selected}.`);
        if (chips[selected] !== chip) throw new Error(`Device ${selected} conflicts with this ESP32-${chip === 5 ? 'C3' : 'S3'} firmware.`);
        return selected;
    }
    function appLayout(machine) {
        if (!Object.hasOwn(chips, machine)) {
            throw new Error(`Unknown device: ${machine}.`);
        }
        const picco = machine === 'picco', a4 = machine === 'eego_a4', c3 = machine === 'x3' || machine === 'x4';
        return Object.freeze({
            appOffset: picco ? 0xe0000 : 0x10000,
            appSize: picco ? 0xe70000 : a4 ? 0x770000 : 0x640000,
            otaOffset: picco ? 0x15000 : 0xe000,
            bootAsset: `bootloader-${c3 ? 'esp32c3' : 'esp32s3'}.bin`,
            partitionAsset: picco ? 'partitions-picco.bin' : a4 ? 'partitions-eego-a4.bin' : 'partitions.bin',
            partitionTable: a4 ? 'the EEGOREAD A4 partition table' : picco ? 'the stock BOOX Picco partition table' : 'the Arduino-ESP32 16 MB partition table'
        });
    }
    // ESP-IDF checksums the preceding partition entries with MD5 (RFC 1321).
    // Web Crypto has no MD5. This input is at most 0xc00 bytes.
    function partitionDigest(entries) {
        const padded = new Uint8Array(Math.ceil((entries.length + 9) / 64) * 64);
        const block = new DataView(padded.buffer);
        padded.set(entries);
        padded[entries.length] = 0x80;
        block.setUint32(padded.length - 8, entries.length * 8, true);
        const state = [0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476];
        const shifts = [7, 12, 17, 22, 5, 9, 14, 20, 4, 11, 16, 23, 6, 10, 15, 21];
        for (let start = 0; start < padded.length; start += 64) {
            let [a, b, c, d] = state;
            for (let i = 0; i < 64; i++) {
                let f, word;
                if (i < 16) { f = (b & c) | (~b & d); word = i; }
                else if (i < 32) { f = (d & b) | (~d & c); word = (5 * i + 1) % 16; }
                else if (i < 48) { f = b ^ c ^ d; word = (3 * i + 5) % 16; }
                else { f = c ^ (b | ~d); word = (7 * i) % 16; }
                const k = Math.floor(Math.abs(Math.sin(i + 1)) * 0x100000000);
                const x = a + f + k + block.getUint32(start + word * 4, true);
                const n = shifts[(i >> 4) * 4 + (i & 3)];
                [a, b, c, d] = [d, (b + ((x << n) | (x >>> (32 - n)))) >>> 0, b, c];
            }
            for (const [i, x] of [a, b, c, d].entries()) state[i] = (state[i] + x) >>> 0;
        }
        const digest = new DataView(new ArrayBuffer(16));
        state.forEach((word, i) => digest.setUint32(i * 4, word, true));
        return new Uint8Array(digest.buffer);
    }
    function readPartitions(bytes, capacity, offset = 0) {
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength), partitions = [];
        for (let pos = offset; pos < offset + 0xc00; pos += 32) {
            const magic = view.getUint16(pos, true);
            if (magic === 0xffff) break;
            if (magic === 0xebeb) {
                const digest = partitionDigest(bytes.subarray(offset, pos));
                if (!digest.every((byte, i) => byte === bytes[pos + 16 + i])) throw new Error('partition table MD5 mismatch');
                break;
            }
            const address = view.getUint32(pos + 4, true), size = view.getUint32(pos + 8, true);
            if (magic !== 0x50aa || !size || address < 0x9000 || address + size > capacity ||
                partitions.some(p => address < p.offset + p.size && p.offset < address + size)) {
                throw new Error('Invalid firmware partition table.');
            }
            const name = new TextDecoder().decode(bytes.subarray(pos + 12, pos + 28)).split('\0')[0];
            partitions.push({name, type: bytes[pos + 2], subtype: bytes[pos + 3], offset: address, size});
        }
        return partitions;
    }
    // Check against the bytes actually downloaded, before adding erased flash.
    function appSegments(bytes) {
        const incomplete = () => { throw new Error('The firmware file is incomplete. Download it again.'); };
        if (bytes.length < 24) incomplete();
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        const segments = [];
        let at = 24;
        for (let i = 0; i < bytes[1]; i++) {
            if (at + 8 > bytes.length) incomplete();
            const address = view.getUint32(at, true), length = view.getUint32(at + 4, true);
            at += 8;
            if (at + length > bytes.length) incomplete();
            segments.push({address, offset: at, length});
            at += length;
        }
        return segments;
    }
    function composeApp(input, {machine, boot, partitions, nvs = null, selectOta = false}) {
        const bytes = new Uint8Array(input), layout = appLayout(machine);
        if (bytes[0] !== 0xe9) throw new Error('Expected an ESP application image.');
        appSegments(bytes);
        const chip = bytes[12] | bytes[13] << 8;
        selectMachine(chip, machine);
        if (bytes.length > layout.appSize) throw new Error(`App image exceeds the ${machine} app partition (${layout.appSize} bytes).`);
        boot = new Uint8Array(boot);
        partitions = new Uint8Array(partitions);
        nvs = nvs == null ? null : new Uint8Array(nvs);
        if (boot.length < 24 || boot.length > 0x8000 || boot[0] !== 0xe9 ||
            (boot[12] | boot[13] << 8) !== chip || partitions.length !== 0xc00) {
            throw new Error('Invalid bundled boot assets. Run package-web.sh to regenerate the distribution.');
        }
        const entries = readPartitions(partitions, flashSize(machine));
        const nvsPartition = entries.find(p => p.type === 1 && p.subtype === 2);
        if (!entries.some(p => p.type === 0 && p.subtype === 0x10 &&
                p.offset === layout.appOffset && p.size === layout.appSize) ||
            !entries.some(p => p.type === 1 && p.subtype === 0 && p.offset === layout.otaOffset && p.size === 0x2000) ||
            (nvs && nvsPartition?.size !== nvs.length)) {
            throw new Error(`Bundled partition table does not match ${machine}.`);
        }
        const flash = new Uint8Array(flashSize(machine)).fill(0xff);
        flash.set(boot, 0);
        flash.set(partitions, 0x8000);
        if (nvs) flash.set(nvs, nvsPartition.offset);
        if (machine === 'picco' || machine === 'eego_a4' || selectOta) {
            // Select valid ota_0; Picco's factory recovery slot remains erased.
            const view = new DataView(flash.buffer);
            view.setUint32(layout.otaOffset, 1, true);
            // A4 follows Arduino boot_app0: a second sequence of zero and erased state.
            if (machine === 'eego_a4') view.setUint32(layout.otaOffset + 0x1000, 0, true);
            else view.setUint32(layout.otaOffset + 24, 2, true);
            view.setUint32(layout.otaOffset + 28, 0x4743989a, true);
        }
        flash.set(bytes, layout.appOffset);
        writeRecord(flash, machine);
        return flash;
    }
    function expandMerged(bytes, selected = 'auto') {
        if (bytes.length < 0x8002 || bytes[0] !== 0xe9 ||
            bytes[0x8000] !== 0xaa || bytes[0x8001] !== 0x50) return null;
        if (bytes.length < 0x8c00) throw new Error('Truncated merged firmware partition table.');
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        const chip = view.getUint16(12, true);
        if (chip !== 5 && chip !== 9) throw new Error('Unsupported chip in merged firmware.');
        if (selected === 'auto') selected = imageRecord(bytes).machine ?? (bytes.length > 0x1000000 ? 'sticky' : 'auto');
        const machine = selectMachine(chip, selected);
        const capacity = flashSize(machine);
        if (bytes.length > capacity) throw new Error(`Merged firmware exceeds ${capacity >> 20} MiB flash on ${machine}.`);
        const partitions = readPartitions(bytes, capacity, 0x8000);
        if (bytes.length !== 0x1000000 && bytes.length !== 0x2000000) {
            for (const p of partitions) {
                if (p.type === 0 && bytes[p.offset] === 0xe9) {
                    appSegments(bytes.subarray(p.offset, p.offset + p.size));
                }
            }
        }
        const app = partitions.some(p => p.type === 0 && p.offset + 24 <= bytes.length &&
            bytes[p.offset] === 0xe9 && view.getUint16(p.offset + 12, true) === chip);
        if (!app) throw new Error('Merged firmware has no matching application image.');
        if (bytes.length === capacity) return bytes;
        const flash = new Uint8Array(capacity).fill(0xff);
        flash.set(bytes);
        if (bytes.length !== 0x1000000) writeRecord(flash, machine);
        return flash;
    }
    // Never add a namespace to a populated dump. Only a live factory u8
    // entry and its checksum may change when switching panels.
    function setFactoryPanel(flash, profile, panel, seed) {
        const part = readPartitions(flash, flash.length, 0x8000).find(p => p.type === 1 && p.subtype === 2 && p.name === 'nvs');
        if (!part || part.size % 4096) return;
        const nvs = flash.subarray(part.offset, part.offset + part.size);
        if (nvs.every(b => b === 0xff)) {
            if (seed.length !== 4096) throw new Error('Invalid X4 Classic factory settings page.');
            nvs.set(seed);
        }
        const view = new DataView(nvs.buffer, nvs.byteOffset, nvs.byteLength);
        function crc32(at, length, seed = 0xffffffff) {
            let crc = ~seed;
            for (let i = at; i < at + length; i++) {
                crc ^= nvs[i];
                for (let bit = 0; bit < 8; bit++) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
            }
            return ~crc >>> 0;
        }
        const checksum = at => crc32(at + 8, 24, crc32(at, 4));
        const decoder = new TextDecoder(), matches = [];
        let namespace;
        for (let page = 0; page < nvs.length; page += 4096) {
            if (![0xfffffffe, 0xfffffffc].includes(view.getUint32(page, true))) continue;
            if (view.getUint32(page + 28, true) !== crc32(page + 4, 24)) continue;
            for (let slot = 0; slot < 126;) {
                const at = page + 64 + slot * 32;
                const state = (nvs[page + 32 + (slot >> 2)] >> (2 * (slot % 4))) & 3;
                slot += state === 2 ? Math.max(1, nvs[at + 2]) : 1;
                if (state !== 2 || nvs[at + 1] !== 1 || nvs[at + 2] !== 1 ||
                    view.getUint32(at + 4, true) !== checksum(at)) continue;
                const name = decoder.decode(nvs.subarray(at + 8, at + 24)).split('\0')[0];
                if (!nvs[at] && name === profile.namespace && nvs[at + 24] > 0 && nvs[at + 24] < 255) {
                    namespace = nvs[at + 24];
                } else if (name === profile.key) matches.push(at);
            }
        }
        for (const at of matches) {
            if (nvs[at] !== namespace) continue;
            nvs[at + 24] = profile.panels[panel];
            view.setUint32(at + 4, checksum(at), true);
        }
    }
    /** Match the OTA app descriptor before writing saved settings. A full
        dump belongs to the user, even if its settings happen to be blank. */
    function blankSettingsPage(flash, machine, inputSize, profile) {
        const seed = profile.nvs_seed;
        if (inputSize === 0x1000000 || inputSize === 0x2000000 ||
            !seed.machines.includes(machine) || !recordArea(flash).every(byte => byte === 0xff)) return null;
        const parts = readPartitions(flash, flash.length, 0x8000);
        const app = bootApp(flash, parts);
        const nvs = parts.find(p => p.type === 1 && p.subtype === 2);
        if (!app || app.size < 112 || flash[app.offset] !== 0xe9 ||
            flash[app.offset + 12] !== 9 || flash[app.offset + 13] !== 0 ||
            !nvs || nvs.size < 4096 || nvs.size % 4096) return null;
        const desc = flash.subarray(app.offset + 32, app.offset + 112);
        const field = offset => new TextDecoder().decode(desc.subarray(offset, offset + 32)).split('\0')[0];
        if (new DataView(desc.buffer, desc.byteOffset).getUint32(0, true) !== 0xabcd5432 ||
            field(16) !== profile.detect.version || field(48) !== profile.detect.project) return null;
        if (!flash.subarray(nvs.offset, nvs.offset + nvs.size).every(b => b === 0xff)) return null;
        return flash.subarray(nvs.offset, nvs.offset + 4096);
    }
    /** Whether every string occurs in `bytes` followed by a NUL, as C strings
        are stored in an app image (how a firmware profile recognises its app). */
    function hasCStrings(bytes, strings) {
        const encoder = new TextEncoder();
        return strings.every(text => {
            const needle = [...encoder.encode(text), 0];
            for (let at = bytes.indexOf(needle[0]); at >= 0 && at + needle.length <= bytes.length;
                at = bytes.indexOf(needle[0], at + 1)) {
                if (needle.every((byte, i) => bytes[at + i] === byte)) return true;
            }
            return false;
        });
    }
    // Match touchmap.py on each launch. Ignore stale markers in inactive OTA slots.
    function bootApp(flash, parts) {
        const slots = parts.filter(p => p.type === 0 && p.subtype >= 0x10 && p.subtype < 0x20)
            .sort((a, b) => a.subtype - b.subtype);
        let target = parts.find(p => p.type === 0 && p.subtype === 0) ?? slots[0];
        const ota = parts.find(p => p.type === 1 && p.subtype === 0);
        if (slots.length && ota) {
            const view = new DataView(flash.buffer, flash.byteOffset, flash.byteLength);
            let newest = 0;
            for (const at of [ota.offset, ota.offset + 4096]) {
                if (at + 32 > ota.offset + ota.size || at + 32 > flash.length) continue;
                const seq = view.getUint32(at, true), state = view.getUint32(at + 24, true);
                if (seq <= newest || seq === 0xffffffff || state === 3 || state === 4) continue;
                // ESP-IDF stores CRC32 of the little-endian sequence, seeded with 0xffffffff.
                let crc = seq;
                for (let i = 0; i < 32; i++) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
                if ((~crc >>> 0) !== view.getUint32(at + 28, true)) continue;
                newest = seq;
                target = slots[(seq - 1) % slots.length];
            }
        }
        return target;
    }
    // Downloads may be bare apps or unpadded merged images. The table
    // can describe partitions beyond the end of the download.
    function activeApp(flash) {
        if (flash[0x8000] !== 0xaa || flash[0x8001] !== 0x50) return flash;
        const target = bootApp(flash, readPartitions(flash, flashSize('sticky'), 0x8000));
        return target ? flash.subarray(target.offset, target.offset + target.size) : new Uint8Array();
    }
    function a4Profile(flash, globalA4, china) {
        const app = activeApp(flash);
        const project = new TextDecoder().decode(app.subarray(80, 112)).split('\0')[0];
        if (project === globalA4.detect.project) return globalA4;
        return hasCStrings(app, china.detect.image_strings) ? china : null;
    }
    return Object.freeze({setFactoryPanel, imageRecord, writeRecord, appSegments, activeApp, a4Profile, blankSettingsPage, flashSize, expandMerged, selectMachine, appLayout, composeApp, hasCStrings});
})();
