/* The browser page's prepareFlash: release apps and X4 Pro .xota updates are
   composed with the board's bundled boot assets; merged images can receive the Seeed first-run setting
   on erased NVS. X4 Classic gets its factory panel setting in NVS. Images are validated before QEMU sees them. CrossPoint's NVS entry
   (its profile, eink-qemu/profiles/crosspoint.json) goes only into apps that
   carry its strings, on the boards it names. */
import { vendorDevice } from './devices.ts';
import '@web/xota.js';
import '@web/flash-image.js';
import classic from '../../profiles/x4c.json' with { type: 'json' };
import seeed from '../../profiles/seeed.json' with { type: 'json' };
import crosspoint from '../../profiles/crosspoint.json' with { type: 'json' };

export interface Flash {
  flash: Uint8Array;
  machine: Machine;
  composed: boolean;
  /** Pre-filled device settings must stay off the vendor network. */
  offline?: boolean;
  /** How an app image was composed, for the status bar and the log; null when the image passed through. */
  composition: string | null;
}

const chipOf = (bytes: Uint8Array) => bytes[12] | (bytes[13] << 8);

async function bootAsset(name: string): Promise<Uint8Array> {
  const response = await fetch(`./boot/${name}`);
  if (!response.ok) {
    const local = ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
    throw new Error(`Could not load the boot file ${name} (HTTP ${response.status}). Reload the page to try again.` +
      (local ? ' Serving a checkout? Run scripts/prepare-resources.sh first.' : ''));
  }
  return new Uint8Array(await response.arrayBuffer());
}

export async function prepareFlash(input: Uint8Array, device: string, progress: (text: string) => void, seedSettings = true,
  panel: keyof typeof classic.panels = 'uc8279-68'): Promise<Flash> {
  const result = await composeFlash(input, device, progress, seedSettings);
  if (result.machine === 'x4c') {
    if (result.flash === input) result.flash = input.slice();
    FlashImage.setFactoryPanel(result.flash, classic, panel, await bootAsset('nvs-x4c.bin'));
  }
  return result;
}

async function composeFlash(input: Uint8Array, device: string, progress: (text: string) => void, seedSettings: boolean): Promise<Flash> {
  let bytes = input;
  const xota = XOTA.isXota(bytes);
  if (xota) {
    progress('Reading and verifying XOTA firmware…');
    bytes = await XOTA.decode(bytes);
  }
  const record = FlashImage.imageRecord(bytes);
  if (device === 'auto') {
    if (record.machine) device = record.machine;
    else if (bytes.length > 0x1000000) device = 'sticky';
    else if (chipOf(bytes) === 9) device = vendorDevice(bytes) ?? 'auto';
  }
  const merged = !xota && FlashImage.expandMerged(bytes, device);
  if (merged) {
    await validateFlash(merged);
    const machine = FlashImage.selectMachine(chipOf(merged), device);
    const page = seedSettings && FlashImage.blankSettingsPage(merged, machine, bytes.length, seeed);
    if (page) {
      const saved = await bootAsset('nvs-seeed.bin');
      if (saved.length !== page.length) throw new Error('Invalid Seeed settings page.');
      page.set(saved);
      FlashImage.writeRecord(merged, machine, true);
    }
    const offline = FlashImage.imageRecord(merged).offline;
    const notice = [];
    if (record.machine && record.machine !== machine) notice.push(`This image was made for ${record.machine}. Starting ${machine}.`);
    if (offline) notice.push('This image has made-up Seeed account settings, so Wi-Fi stays off. Choose “Show Seeed’s first-run guide” with the original download to use Wi-Fi.');
    return { flash: merged, machine, composed: false, offline, composition: notice.join(' ') || null };
  }
  if (bytes.length === 0x1000000 || bytes.length === 0x2000000) {
    throw new Error('This file is not an ESP flash image: no bootloader or partition table.');
  }
  if (bytes[0] !== 0xe9) {
    throw new Error('Choose a firmware .bin, an X4 Pro .xota update, or a 16 or 32 MiB flash dump.');
  }
  await validateApp(bytes);
  const chip = chipOf(bytes);
  if (chip !== 5 && chip !== 9) throw new Error(`Unsupported ESP chip ID ${chip}; expected ESP32-C3 (5) or ESP32-S3 (9).`);
  const machine = FlashImage.selectMachine(chip, device);
  const layout = FlashImage.appLayout(machine);
  const capacity = FlashImage.flashSize(machine) >> 20;
  progress(`Composing ${capacity} MiB flash image…`);
  const seed = crosspoint.nvs_seed.machines.includes(machine) && FlashImage.hasCStrings(bytes, crosspoint.detect.image_strings);
  const [boot, partitions, nvs] = await Promise.all([
    bootAsset(layout.bootAsset), bootAsset(layout.partitionAsset), seed ? bootAsset('nvs-crosspoint.bin') : null,
  ]);
  const composition = `Composed ${capacity} MiB flash from the ${xota ? 'XOTA update' : 'app'} with ${layout.partitionTable}` +
    (seed ? ` and ${crosspoint.title}'s NVS entry` : '');
  return { flash: FlashImage.composeApp(bytes, { machine, boot, partitions, nvs, selectOta: xota }), machine, composed: true, composition };
}

async function validateApp(bytes: Uint8Array): Promise<void> {
  const invalid = (reason: string): never => { throw new Error(`Invalid ESP application image: ${reason}.`); };
  if (bytes[0] !== 0xe9) invalid('bad header');
  const segments = FlashImage.appSegments(bytes);
  if (!segments.length || segments.length > 16) invalid('bad segment count');
  let offset = 24, checksum = 0xef;
  for (const segment of segments) {
    const { address, length } = segment;
    if (length > 0x1000000 || address + length > 0x100000000) invalid('invalid segment length');
    offset = segment.offset + length;
    for (let i = segment.offset; i < offset; i++) checksum ^= bytes[i];
  }
  const checksumOffset = Math.floor(offset / 16) * 16 + 15;
  if (checksumOffset >= bytes.length) invalid('truncated checksum');
  if (bytes[checksumOffset] !== checksum) invalid('checksum mismatch');
  if (bytes[23] > 1) invalid('invalid appended-hash flag');
  if (bytes[23] === 1) {
    const end = checksumOffset + 1;
    if (end + 32 > bytes.length) invalid('truncated SHA-256 digest');
    const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes.slice(0, end)));
    if (!digest.every((value, i) => value === bytes[end + i])) invalid('SHA-256 mismatch');
  }
}

async function validateFlash(bytes: Uint8Array): Promise<void> {
  // The second-stage bootloader is an ESP image too, before the partition table.
  try { await validateApp(bytes.subarray(0, 0x8000)); } catch (error) {
    throw new Error((error as Error).message.replace('application image', 'bootloader'));
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let applications = 0;
  for (let offset = 0x8000; offset < 0x8c00; offset += 32) {
    const magic = view.getUint16(offset, true);
    if (magic === 0xffff || magic === 0xebeb) break;
    if (magic !== 0x50aa) throw new Error('Invalid firmware partition table.');
    const address = view.getUint32(offset + 4, true), size = view.getUint32(offset + 8, true);
    if (!size || address < 0x9000 || address + size > bytes.length) throw new Error('Invalid firmware partition bounds.');
    if (bytes[offset + 2] === 0 && bytes[address] === 0xe9) {
      if (chipOf(bytes.subarray(address)) !== chipOf(bytes)) throw new Error('An application in this flash image is for a different chip than its bootloader.');
      await validateApp(bytes.subarray(address, address + size));
      applications++;
    }
  }
  if (!applications) throw new Error('The flash image contains no valid ESP application.');
}
