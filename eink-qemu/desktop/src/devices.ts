import type { FirmwareInfo, Settings } from './types';

export const devicesOf = (chip: FirmwareInfo['chip']): Machine[] =>
  chip === 'ESP32-C3' ? ['x3', 'x4'] : chip === 'ESP32-S3' ? ['x4pro', 'picco', 'eego_a4', 'sticky'] : [];

/** Mirrors core/src/firmware.rs: a saved choice, a filename hint, then the chip default. */
export function deviceOf(chip: FirmwareInfo['chip'], path: string, remembered?: Settings['device'], size = 0): Machine | null {
  const devices = devicesOf(chip);
  if (remembered && remembered !== 'auto' && devices.includes(remembered)) return remembered;
  if (chip === 'ESP32-S3' && size > 0x1000000) return 'sticky';
  const tokens = (path.split('/').pop() ?? '').split(/[^A-Za-z0-9]+/).map((token) => token.toLowerCase());
  if (chip === 'ESP32-C3' && tokens.includes('x4') && !tokens.includes('x3')) return 'x4';
  if (chip === 'ESP32-S3' && tokens.includes('picco')) return 'picco';
  if (chip === 'ESP32-S3' && tokens.includes('sticky')) return 'sticky';
  if (chip === 'ESP32-S3' && (tokens.includes('eego') || tokens.includes('eegoread'))) return 'eego_a4';
  return devices[0] ?? null;
}

/** Recheck the current file when starting. The firmware card may have only metadata. */
export function selectedDevice(device: Settings['device'], firmware: Pick<FirmwareInfo, 'chip' | 'name' | 'size'> | null,
  image?: Uint8Array): Machine | null {
  if (device !== 'auto') return device;
  const recorded = image && FlashImage.imageRecord(image).machine;
  return recorded ?? deviceOf(firmware?.chip ?? null, firmware?.name ?? '', undefined, firmware?.size);
}

export const shortNames: Record<Machine, string> = {
  x3: 'X3', x4: 'X4', x4pro: 'X4 Pro', picco: 'BOOX Picco', eego_a4: 'EEGO A4', sticky: 'reTerminal Sticky',
};
export const machines = Object.keys(shortNames) as Machine[];

export function screenSize(machine: Machine): [number, number] {
  return machine === 'x3' ? [528, 792] : machine === 'eego_a4' ? [552, 768] : [480, 800];
}

export function machineName(machine: Machine) {
  const name = machine === 'eego_a4' ? 'EEGO Reader A4' : machine === 'sticky' ? 'Seeed Studio reTerminal Sticky'
    : machine === 'picco' ? shortNames[machine] : 'Xteink ' + shortNames[machine];
  return name + ' · ' + screenSize(machine).join(' × ');
}

export function panelFor(machine: Machine | null, panel: string, stickyPanel = panel) {
  if (machine === 'sticky') return stickyPanel === 'ssd2677' ? stickyPanel : 'ssd1677';
  return panel === 'uc8179' ? panel : 'uc8279-68';
}
