// Set EINK_QEMU_TEST_STICKY to the unmodified Seeed 1.2.0 merged download.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {registerHooks} from 'node:module';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';

const source = process.env.EINK_QEMU_TEST_STICKY;
test('reopening the CLI-prepared Seeed image keeps offline mode', {skip: !source}, async t => {
    const dir = mkdtempSync(join(tmpdir(), 'sticky test '));
    t.after(() => rmSync(dir, {recursive: true, force: true}));
    const output = join(dir, 'flash.bin');
    execFileSync(process.env.PYTHON || 'python3', [
        fileURLToPath(new URL('../mkflash.py', import.meta.url)), '--machine', 'sticky', source, output,
    ]);
    const hooks = registerHooks({
        resolve(specifier, context, next) {
            if (specifier.startsWith('@web/')) {
                return next(new URL('../wasm/web/' + specifier.slice(5), import.meta.url).href, context);
            }
            return next(specifier, context);
        },
    });
    t.after(() => hooks.deregister());
    const {prepareFlash} = await import('../desktop/src/firmware.ts');
    const bytes = new Uint8Array(readFileSync(output));
    const result = await prepareFlash(bytes.slice(), 'sticky', () => {});
    assert.deepEqual(result.flash, bytes);
    assert.equal(result.offline, true);
});
