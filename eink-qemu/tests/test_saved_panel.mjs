// Exercise the browser settings store with the persisted key from the X4 Pro release.
import assert from 'node:assert/strict';
import {registerHooks} from 'node:module';
import {test} from 'node:test';
import {panelFor} from '../desktop/src/devices.ts';

test('X4 Classic, Sticky and X4 Pro keep independent panel choices', async t => {
  const storage = new Map([['eink-qemu-panel', 'uc8179']]);
  const globals = {
    window: {}, location: new URL('http://localhost/'),
    localStorage: {getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v)},
  };
  for (const [key, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, {configurable: true, value});
    t.after(() => original ? Object.defineProperty(globalThis, key, original) : delete globalThis[key]);
  }
  const hooks = registerHooks({
    resolve(specifier, context, next) {
      // AppError uses a TypeScript parameter property outside Node's strip-only subset.
      if (specifier === './types') return {shortCircuit: true, url: 'data:text/javascript,export class AppError extends Error{}'};
      if (specifier.startsWith('./') && !specifier.endsWith('.ts')) specifier += '.ts';
      return next(specifier, context);
    },
  });
  t.after(() => hooks.deregister());
  const {browser} = await import('../desktop/src/backend-browser.ts');
  const panel = async device => {
    const settings = await browser.settings({device});
    return panelFor(device, settings);
  };
  assert.equal(await panel('x4pro'), 'uc8179');
  assert.equal(await panel('sticky'), 'ssd1677');
  await browser.settings({stickyPanel: 'ssd2677'});
  assert.equal(await panel('x4c'), 'uc8279-68');
  await browser.settings({x4cPanel: 'ssd1677'});
  assert.equal(await panel('x4c'), 'ssd1677');
  assert.equal(storage.get('eink-qemu-x4c-panel'), 'ssd1677');
  assert.equal(storage.get('eink-qemu-panel'), 'uc8179');
  assert.equal(storage.get('eink-qemu-sticky-panel'), 'ssd2677');
  assert.equal(await panel('x4pro'), 'uc8179');
  assert.equal(await panel('sticky'), 'ssd2677');
});
