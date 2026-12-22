// Run with: node --test eink-qemu/tests/test_devices.mjs
import assert from 'node:assert/strict';
import test from 'node:test';
import '../wasm/web/flash-image.js';
import { readFileSync } from 'node:fs';
import { deviceOf, devicesOf, selectedDevice, screenSize, panelFor, linkedPanel } from '../desktop/src/devices.ts';

test('shared Rust/TypeScript matrix: filename, folder and remembered-choice cases', () => {
  const cases = JSON.parse(readFileSync(new URL('./device-cases.json', import.meta.url)));
  for (const [marker, expected] of cases.markers) {
    const payload = new TextEncoder().encode(marker + 'CROSSPOINT-BOARD-V1:x4c;');
    const bytes = new Uint8Array(32 + payload.length);
    bytes.set([0xe9, 1]);
    new DataView(bytes.buffer).setUint32(28, marker.length, true);
    bytes.set(payload, 32);
    assert.equal(deviceOf('ESP32-S3', 'app.bin', null, bytes.length, bytes), expected);
    assert.equal(deviceOf('ESP32-S3', 'picco.bin', null, bytes.length, bytes), 'picco');
    assert.equal(deviceOf('ESP32-C3', 'app.bin', null, bytes.length, bytes), 'x3');
    bytes[1] = 2;
    assert.equal(deviceOf('ESP32-S3', 'app.bin', null, bytes.length, bytes), 'x4pro');
  }
  for (const [index, chip] of ['ESP32-C3', 'ESP32-S3'].entries()) {
    for (const [name, ...defaults] of cases.names) {
      for (const prefix of cases.prefixes) {
        for (const remembered of cases.remembered) {
          const path = `${prefix}${name}.bin`;
          const expected = devicesOf(chip).includes(remembered) ? remembered : defaults[index];
          assert.equal(deviceOf(chip, path, remembered), expected, `${chip} ${path} ${remembered}`);
        }
      }
    }
  }
});

test('legacy Auto resolves to the same board used for display and boot; explicit choices remain explicit', () => {
  for (const [chip, name, expected] of [
    ['ESP32-C3', 'crosspoint-x4.bin', 'x4'],
    ['ESP32-C3', 'crosspoint-x3-x4.bin', 'x3'],
    ['ESP32-S3', 'firmware-picco.bin', 'picco'],
    ['ESP32-S3', 'firmware.bin', 'x4pro'],
  ]) assert.equal(selectedDevice('auto', { chip, name }), expected);
  assert.equal(selectedDevice('x3', { chip: 'ESP32-C3', name: 'x4.bin' }), 'x3');
  assert.equal(selectedDevice('x4pro', { chip: 'ESP32-C3', name: 'x4.bin' }), 'x4pro');
  assert.equal(selectedDevice('auto', null), null);
});

test('filename hints and saved choices match core/src/firmware.rs', () => {
  for (const [chip, path, remembered, expected] of [
    ['ESP32-C3', 'crosspoint-1.6.5-x3.bin', undefined, 'x3'],
    ['ESP32-C3', 'crosspoint-1.6.5-x4.bin', undefined, 'x4'],
    ['ESP32-C3', 'crosspoint-1.6.5-x3-x4.bin', undefined, 'x3'],
    ['ESP32-C3', 'CROSSPOINT_X4.BIN', undefined, 'x4'],
    ['ESP32-C3', 'crosspoint-x4pro.bin', undefined, 'x3'],
    ['ESP32-C3', '/build/x4/firmware.bin', undefined, 'x3'],
    ['ESP32-C3', '/build/x3/firmware-x4.bin', undefined, 'x4'],
    ['ESP32-C3', 'picco.bin', undefined, 'x3'],
    ['ESP32-S3', 'firmware.bin', undefined, 'x4pro'],
    ['ESP32-S3', 'firmware-PICCO.bin', undefined, 'picco'],
    ['ESP32-S3', '/build/picco/firmware.bin', undefined, 'x4pro'],
    ['ESP32-S3', 'firmware-x3-x4.bin', undefined, 'x4pro'],
    ['ESP32-C3', 'x4.bin', 'x3', 'x3'],
    ['ESP32-C3', 'x3.bin', 'x4', 'x4'],
    ['ESP32-S3', 'picco.bin', 'x4pro', 'x4pro'],
    ['ESP32-C3', 'x4.bin', 'picco', 'x4'],
    ['ESP32-C3', 'x4.bin', 'auto', 'x4'],
  ]) assert.equal(deviceOf(chip, path, remembered), expected, `${chip} ${path} ${remembered}`);
});

test('only boards for the chip are offered, default first', () => {
  assert.deepEqual(devicesOf('ESP32-C3'), ['x3', 'x4']);
  assert.deepEqual(devicesOf('ESP32-S3'), ['x4pro', 'x4c', 'picco', 'eego_a4', 'sticky']);
  assert.deepEqual(devicesOf(null), []);
  assert.equal(deviceOf(null, 'x4.bin'), null);
});

test('large S3 images suggest Sticky and explicit choices survive detection', () => {
  assert.equal(deviceOf('ESP32-S3', 'image.bin', undefined, 0x1000001), 'sticky');
  assert.equal(deviceOf('ESP32-S3', 'sticky.bin', 'eego_a4', 0x2000000), 'eego_a4');
  assert.equal(selectedDevice('auto', { chip: 'ESP32-S3', name: 'dump.bin', size: 0x2000000 }), 'sticky');
});

test('a panel link changes only the reader identified from the file', () => {
  const machine = selectedDevice('auto', { chip: 'ESP32-S3', name: 'book-x4c.bin', size: 64 });
  assert.deepEqual(linkedPanel(machine, 'ssd1677'), { x4cPanel: 'ssd1677' });
  assert.deepEqual(linkedPanel(machine, 'uc8179'), { x4cPanel: 'uc8179' });
  assert.deepEqual(linkedPanel('x4pro', 'uc8179'), { panel: 'uc8179' });
  assert.deepEqual(linkedPanel('sticky', 'ssd2677'), { stickyPanel: 'ssd2677' });
  assert.deepEqual(linkedPanel('x4pro', 'ssd1677'), {});
});

test('portrait sizes and panel defaults survive switching between S3 boards', () => {
  assert.deepEqual(screenSize('eego_a4'), [552, 768]);
  assert.deepEqual(screenSize('sticky'), [480, 800]);
  assert.deepEqual(screenSize('x4c'), [480, 800]);
  const settings = {panel: 'uc8179', x4cPanel: 'ssd1677', stickyPanel: 'ssd2677'};
  assert.equal(panelFor('sticky', settings), 'ssd2677');
  assert.equal(panelFor('x4c', settings), 'ssd1677');
  assert.equal(panelFor('x4pro', settings), 'uc8179');
});

test('Auto rechecks the current image record before filename and chip on every start', () => {
  const image = new Uint8Array(0x8c40);
  for (const [chip, recorded, hint, fallback] of [
    ['ESP32-C3', 'x4', 'x3', 'x3'],
    ['ESP32-S3', 'x4c', 'picco', 'x4pro'],
    ['ESP32-S3', 'picco', 'eego_a4', 'x4pro'],
    ['ESP32-S3', 'eego_a4', 'picco', 'x4pro'],
  ]) {
    const firmware = {chip, name: 'flash.bin', size: 0x1000000};
    image.fill(0xff);
    assert.equal(selectedDevice('auto', firmware, image), fallback);
    image.set(new TextEncoder().encode(`eink-qemu machine=${recorded}\n`), 0x8c00);
    assert.equal(selectedDevice('auto', firmware, image), recorded);
    firmware.name = hint + '.bin';
    assert.equal(selectedDevice('auto', firmware, image), recorded);
    assert.equal(selectedDevice(fallback, firmware, image), fallback);
    image.fill(0xff);
    assert.equal(selectedDevice('auto', firmware, image), hint);
  }
});

test('vendor downloads with generic names follow the boot app after filename hints', () => {
  for (const [marker, board] of [['EEGOREADER-A4\0airpage.eegoread.cn\0', 'eego_a4'],
    ['eegoread_firmware', 'eego_a4'], ['reterminal_template', 'sticky']]) {
    const image = new Uint8Array(128);
    image.set(new TextEncoder().encode(marker), 80);
    const info = { chip: 'ESP32-S3', name: 'firmware', size: image.length };
    assert.equal(selectedDevice('auto', info, image), board);
    assert.equal(selectedDevice('auto', { ...info, name: 'x4pro.bin' }, image), 'x4pro');
    assert.equal(selectedDevice('picco', info, image), 'picco');
  }
});
