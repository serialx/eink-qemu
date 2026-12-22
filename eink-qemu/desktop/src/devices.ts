import crosspoint from '../../profiles/crosspoint.json' with { type: 'json' };
import stock from '../../profiles/xteink-stock.json' with { type: 'json' };
import china from '../../profiles/eego-china.json' with { type: 'json' };
import globalA4 from '../../profiles/eego-global.json' with { type: 'json' };
import seeed from '../../profiles/seeed.json' with { type: 'json' };
import type { FirmwareInfo, Settings } from './types';

export const devicesOf = (chip: FirmwareInfo['chip']): Machine[] =>
  chip === 'ESP32-C3' ? ['x3', 'x4'] : chip === 'ESP32-S3' ? ['x4pro', 'x4c', 'picco', 'eego_a4', 'sticky'] : [];

const markers = [crosspoint, stock].flatMap(profile => Object.entries(profile.detect.board_markers));

function markedBoard(app: Uint8Array): Machine | null {
  if (app[0] !== 0xe9) return null;
  let segments;
  try { segments = FlashImage.appSegments(app); } catch { return null; }
  // Single-byte decoding preserves ASCII and NUL, even in arbitrary binary data.
  const decoder = new TextDecoder('latin1');
  let found: Machine | null = null;
  for (const { offset, length } of segments) {
    const text = decoder.decode(app.subarray(offset, offset + length));
    for (const [board, marker] of markers) {
      const at = text.indexOf(marker);
      if (at < 0) continue;
      if (found || text.indexOf(marker, at + marker.length) >= 0) return null;
      found = board as Machine;
    }
  }
  return found;
}

/** Mirror core/src/firmware.rs. Ignore markers in inactive OTA slots. */
export function vendorDevice(image: Uint8Array): Machine | null {
  const app = FlashImage.activeApp(image);
  const board = markedBoard(app);
  if (board) return board;
  const project = new TextDecoder().decode(app.subarray(80, 112)).split('\0')[0];
  if (project === seeed.detect.project) return 'sticky';
  return FlashImage.a4Profile(image, globalA4, china) ? 'eego_a4' : null;
}

export function deviceOf(chip: FirmwareInfo['chip'], path: string, remembered?: Settings['device'], size = 0, image?: Uint8Array): Machine | null {
  const devices = devicesOf(chip);
  if (remembered && remembered !== 'auto' && devices.includes(remembered)) return remembered;
  if (chip === 'ESP32-S3' && size > 0x1000000) return 'sticky';
  const tokens = (path.split('/').pop() ?? '').split(/[^A-Za-z0-9]+/).map((token) => token.toLowerCase());
  if (chip === 'ESP32-C3' && tokens.includes('x4') && !tokens.includes('x3')) return 'x4';
  if (chip === 'ESP32-S3' && tokens.includes('picco')) return 'picco';
  if (chip === 'ESP32-S3' && tokens.includes('sticky')) return 'sticky';
  if (chip === 'ESP32-S3' && (tokens.includes('eego') || tokens.includes('eegoread'))) return 'eego_a4';
  if (chip === 'ESP32-S3' && !tokens.includes('x4pro')) {
    if (tokens.some((t, i) => ['x4c', 'x4cla', 'x4classic'].includes(t) || (t === 'x4' && tokens[i + 1] === 'classic'))) return 'x4c';
    if (image) return vendorDevice(image) ?? 'x4pro';
  }
  return devices[0] ?? null;
}

/** Recheck the current file when starting. The firmware card may have only metadata. */
export function selectedDevice(device: Settings['device'], firmware: Pick<FirmwareInfo, 'chip' | 'name' | 'size'> | null,
  image?: Uint8Array): Machine | null {
  if (device !== 'auto') return device;
  const recorded = image && FlashImage.imageRecord(image).machine;
  return recorded ?? deviceOf(firmware?.chip ?? null, firmware?.name ?? '', undefined, firmware?.size, image);
}

export const shortNames: Record<Machine, string> = {
  x3: 'X3', x4: 'X4', x4pro: 'X4 Pro', x4c: 'X4 Classic', picco: 'BOOX Picco', eego_a4: 'EEGOREAD A4', sticky: 'reTerminal Sticky',
};
export const machines = Object.keys(shortNames) as Machine[];

export function screenSize(machine: Machine): [number, number] {
  return machine === 'x3' ? [528, 792] : machine === 'eego_a4' ? [552, 768] : [480, 800];
}

export function machineName(machine: Machine) {
  const name = machine === 'sticky' ? 'Seeed Studio reTerminal Sticky'
    : machine === 'picco' || machine === 'eego_a4' ? shortNames[machine] : 'Xteink ' + shortNames[machine];
  return name + ' · ' + screenSize(machine).join(' × ');
}

export const panelKey = (machine: Machine | null) =>
  machine === 'sticky' ? 'stickyPanel' : machine === 'x4c' ? 'x4cPanel' : 'panel';

export function linkedPanel(machine: Machine, panel: string): Partial<Pick<Settings, ReturnType<typeof panelKey>>> | null {
  const uc = panel === 'uc8179' || panel === 'uc8279-68';
  if (machine === 'x4pro' && uc) return { panel };
  if (machine === 'x4c' && (uc || panel === 'ssd1677')) return { x4cPanel: panel };
  if (machine === 'sticky' && (panel === 'ssd1677' || panel === 'ssd2677')) return { stickyPanel: panel };
  return null;
}

export function panelFor(machine: Machine | null, settings: Pick<Settings, ReturnType<typeof panelKey>>) {
  return settings[panelKey(machine)];
}
