/// <reference types="vite/client" />
// Globals installed by the browser page's dependency-free modules
// (../wasm/web): imported as modules here, or loaded as classic scripts by
// the web build's index.html (vite.config.ts).
type Machine = 'x3' | 'x4' | 'x4pro' | 'x4c' | 'picco' | 'eego_a4' | 'sticky';
declare const FlashImage: {
  imageRecord(bytes: Uint8Array): { machine: Machine | null; offline: boolean };
  writeRecord(flash: Uint8Array, machine: Machine, offline?: boolean): void;
  setFactoryPanel(flash: Uint8Array, profile: { namespace: string; key: string; panels: Record<string, number> },
    panel: string, seed: Uint8Array): void;
  blankSettingsPage(flash: Uint8Array, machine: Machine, inputSize: number, profile: {
    detect: { project: string; version: string }; nvs_seed: { machines: string[] };
  }): Uint8Array | null;
  appSegments(bytes: Uint8Array): { address: number; offset: number; length: number }[];
  flashSize(machine: Machine): number;
  selectMachine(chip: number, selected?: string): Machine;
  appLayout(machine: Machine): { bootAsset: string; partitionAsset: string; partitionTable: string };
  activeApp(flash: Uint8Array): Uint8Array;
  a4Profile(flash: Uint8Array,
    globalA4: { detect: { project: string }; touch_map: string },
    china: { detect: { image_strings: string[] }; touch_map: string }
  ): { touch_map: string; machine_options?: Record<string, string> } | null;
  hasCStrings(bytes: Uint8Array, strings: string[]): boolean;
  expandMerged(bytes: Uint8Array, selected?: string): Uint8Array | null | false;
  composeApp(app: Uint8Array, options: {
    machine: Machine; boot: ArrayBuffer | Uint8Array; partitions: ArrayBuffer | Uint8Array;
    nvs?: ArrayBuffer | Uint8Array | null; selectOta?: boolean;
  }): Uint8Array;
};
declare const XOTA: {
  isXota(bytes: Uint8Array): boolean;
  decode(bytes: Uint8Array, maxAppSize?: number): Promise<Uint8Array>;
};
declare module '@web/flash-image.js';
declare module '@web/xota.js';
/* fat.js, sd-ops.js and sd-store.js, in the web build only. */
declare const FAT: { isValidName(name: string): boolean };
declare function sdExecute(image: Uint8Array, op: string, args: Record<string, unknown>): unknown;
declare function sdMutates(op: string): boolean;
declare function sdSyncInfo(image: Uint8Array): void;
declare const sdStore: {
  load(): Promise<{ bytes: Uint8Array; revision: number } | null>;
  save(bytes: Uint8Array, revision: number, force?: boolean): Promise<number>;
  onSaved(listener: (revision: number) => void): void;
};

interface Window {
  /** coi-serviceworker.js will reload the page once its worker is active. */
  coiReloading?: boolean;
  /** Seconds from boot to the Home screen; a hook for the acceptance tests. */
  bootTimeSeconds?: number | null;
  /** The browser backend's explorer and card, for the acceptance tests. */
  einkQemu?: {
    sdCall(op: string, args?: Record<string, unknown>): Promise<unknown>;
    image(): Uint8Array | null;
    saving(): number;
    snapshotPending(): boolean;
  };
}
