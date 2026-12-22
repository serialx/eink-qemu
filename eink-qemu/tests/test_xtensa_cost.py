"""Execute real Xtensa code to check cost accounting and clock transitions."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
QEMU = Path(os.environ.get('QEMU_XTENSA', ROOT / 'build/qemu-system-xtensa'))
CC = Path(os.environ.get('XTENSA_CC', Path.home() / '.platformio/packages/toolchain-xtensa-esp-elf/bin/xtensa-esp32s3-elf-gcc'))


@unittest.skipUnless(QEMU.exists() and CC.exists(), 'requires Xtensa QEMU and compiler')
class XtensaCosts(unittest.TestCase):
    cache_rates = ['driver=esp32s3.soc.clk,property=cache-clock-rates,value=on']

    def execute(self, operations, props=(), clock=False, single=False, setup=(), machine="esp32s3",
                globals=(), iterations=10000, app_cpu=False):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'probe.S'
            elf = Path(tmp) / 'probe.elf'
            code = ['.text', '.global _start', '_start:',
                    'movi a1, 0x3fce0000', 'movi a2, 0', 'wsr a2, PS', 'rsync',
                    'movi a2, 1', 'wsr a2, CPENABLE', 'rsync',
                    'movi a8, 0x3fc90000', 'movi a9, 0x60023004',
                    'movi a6, 0x3fc91000', 'movi a7, 0x60023044']
            code += list(setup)
            for i, op in enumerate(operations):
                if clock == 'dividers':
                    code += ['movi a2, 0x600c0060', f'movi a3, {i + 1}',
                             's32i a3, a2, 0', 'memw']
                elif clock:
                    # Same function/TBs at 240, 160, 80 and XTAL 40 MHz.
                    phase = i % 4
                    code += ['movi a2, 0x600c0010',
                             f'movi a3, {max(0, 2 - phase)}',
                             's32i a3, a2, 0',
                             'movi a3, 0x28400' if phase < 3 else
                             'movi a3, 0x28000',
                             's32i a3, a2, 0x50', 'memw']
                code += ['movi a2, 0x40000000', 's32i a2, a9, 0', 'memw',
                         'l32i a4, a9, 0x40', f'movi a10, {iterations}', 'movi a11, 17', 'movi a12, 3']
                if clock:
                    code += ['call0 common_loop']
                else:
                    code += [f'loop{i}:', op, 'addi a10, a10, -1', f'bnez a10, loop{i}']
                code += ['movi a2, 0x40000000', 's32i a2, a9, 0', 'memw',
                         'l32i a5, a9, 0x40', 'sub a5, a5, a4', f's32i a5, a8, {4*i}']
            code += ['movi a2, 1', f's32i a2, a8, {4*len(operations)}', 'done: j done',
                     'common_loop: nop', 'addi a10, a10, -1', 'bnez a10, common_loop', 'ret',
                     'callee: ret']
            src.write_text('\n'.join(code)+'\n')
            subprocess.run([str(CC), '-nostdlib', '-Wl,-Ttext=0x40380000',
                            '-Wl,-e,_start', '-Wl,--no-relax', '-o', str(elf), str(src)],
                           check=True, capture_output=True)
            cmd=[str(QEMU), '-L', str(ROOT/'pc-bios'), '-M', machine, '-kernel', str(elf),
                 '-icount', 'shift=0,sleep=off', '-display', 'none', '-serial', 'none',
                 '-monitor', 'none', '-nic', 'none', '-qmp', 'stdio']
            if app_cpu:
                # -kernel only installs a jump in core 0's private ROM.
                # Use ELF32 e_entry, past any assembler literal pool.
                entry = int.from_bytes(elf.read_bytes()[24:28], 'little')
                cmd += ['-device', f'loader,addr={entry},cpu-num=1']
            for prop in props: cmd += ['-global', 'xtensa-cpu.'+prop]
            for prop in globals: cmd += ['-global', prop]
            if single: cmd += ['-accel', 'tcg,one-insn-per-tb=on']
            with tempfile.TemporaryFile() as err:
                p=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=err,text=True)
                try:
                    greeting=p.stdout.readline()
                    if not greeting:
                        err.seek(0); self.fail(err.read().decode())
                    def qmp(command, **args):
                        p.stdin.write(json.dumps({'execute':command,'arguments':args})+'\n');p.stdin.flush()
                        while True:
                            line=p.stdout.readline()
                            if not line:
                                err.seek(0);self.fail(err.read().decode())
                            reply=json.loads(line)
                            if 'event' not in reply:
                                self.assertIn('return', reply);return reply['return']
                    qmp('qmp_capabilities')
                    end=time.monotonic()+10
                    while time.monotonic()<end:
                        reply=qmp('human-monitor-command', **{'command-line':f'xp /{len(operations)+1}wx 0x3fc90000'})
                        values=[int(x,16) for x in re.findall(r'0x([0-9a-f]{8})',reply)]
                        if values[-1] == 1:
                            if clock:
                                info = qmp('human-monitor-command',
                                           **{'command-line': 'info jit'})
                                count = re.search(r'TB flush count\s+(\d+)',
                                                  info)
                                self.assertIsNotNone(count, info)
                                return values[:-1], int(count[1])
                            return values[:-1]
                        time.sleep(0.01)
                    self.fail(reply)
                finally:
                    p.terminate();p.wait(timeout=5);p.stdin.close();p.stdout.close()

    def test_instruction_classes_and_mmio_refunds(self):
        ops=['nop','l32i a11, a6, 0','s32i a11, a6, 0','mull a11, a11, a12',
             'quou a11, a11, a12','call0 callee','add.s f0, f0, f0',
             'l32i a11, a7, 0','s32i a11, a7, 0','madd.s f0, f1, f2']
        baseline=self.execute(ops)
        for i,n in enumerate(baseline): self.assertAlmostEqual(n,800 if i==5 else 480,delta=2)
        for prop,indices in [('load',[1,7]),('store',[2,8]),('mul',[3]),('div',[4]),('call',[5]),('fpu',[6]),('fma',[9]),('branch',list(range(10)))]:
            with self.subTest(prop=prop):
                values=self.execute(ops,[f'cost-{prop}=3'])
                for i,(a,b) in enumerate(zip(values,baseline)):
                    # call0 and ret both receive the call/return cost.
                    expected=960 if prop=='call' and i==5 else 480
                    # The assembler expands the far call into l32r/callx0.
                    affected = i in indices or (prop=='load' and i==5)
                    self.assertAlmostEqual(a-b,expected if affected else 0,delta=3)

    def test_cached_blocks_follow_clock_changes(self):
        values, _ = self.execute(['nop'] * 4, ['cost-clock-scaling=on',
                                               'cost-sram-ns=4'], clock=True)
        for a,scale in zip(values,[1,1.5,3,6]):self.assertAlmostEqual(a/values[0],scale,delta=.005)

    def test_clock_switches_reuse_translations(self):
        props = ['cost-clock-scaling=on', 'cost-sram-ns=4']
        _, initial = self.execute(['nop'] * 4, props, clock=True,
                                  globals=self.cache_rates)
        values, final = self.execute(['nop'] * 12, props, clock=True,
                                     globals=self.cache_rates)
        for ticks, scale in zip(values, [1, 1.5, 3, 6] * 3):
            self.assertAlmostEqual(ticks / values[0], scale, delta=.005)
        self.assertEqual(final, initial)

    def test_clock_dividers_bound_cached_variants(self):
        props = ['cost-clock-scaling=on', 'cost-sram-ns=4']
        ticks, flushes = self.execute(['nop'] * 12, props, clock='dividers',
                                      globals=self.cache_rates, iterations=1000)
        self.assertGreaterEqual(flushes, len(ticks) - 1)
        for divider, value in enumerate(ticks, 2):
            self.assertAlmostEqual(value / ticks[0], divider / 2, delta=.05)

    def test_clock_change_in_loop(self):
        # Write CPUPERIOD_SEL on the middle iteration. The loop has
        # already been chained at 240 MHz when we switch to 80 MHz.
        setup = ['movi a13, 0x600c0010', 'movi a14, 5000',
                 'movi a15, 2', 's32i a15, a13, 0', 'memw']
        props = ['cost-clock-scaling=on', 'cost-sram-ns=4']

        def timed(period):
            operation = (f'bne a10, a14, 1f\nmovi a15, {period}\n'
                         's32i a15, a13, 0\nmemw\n1: nop')
            return self.execute([operation], props, setup=setup,
                                globals=self.cache_rates)[0]

        self.assertAlmostEqual(timed(0) / timed(2), 2, delta=.005)

    def measure_clock(self, offset):
        # Same subroutine and instruction addresses on every call.
        return ['movi a2, 0x40000000', 's32i a2, a9, 0', 'memw',
                'l32i a4, a9, 0x40', 'movi a10, 10000', 'call0 common_loop',
                'movi a2, 0x40000000', 's32i a2, a9, 0', 'memw',
                'l32i a5, a9, 0x40', 'sub a5, a5, a4',
                f's32i a5, a8, {offset}']

    def test_clock_change_from_other_core(self):
        # Core 0 warms its loop, then releases core 1. Core 1 changes
        # the shared clock and stalls itself before the second reading.
        setup = ['movi a13, 0x600c0000', 'rsr a2, PRID', 'bbsi a2, 13, app',
                 'movi a3, 2', 's32i a3, a13, 16', 'memw']
        setup += self.measure_clock(0)
        setup += ['movi a3, 2', 's32i a3, a13, 0', 'memw',
                  'poll: l32i a3, a13, 0', 'bnei a3, 3, poll']
        setup += self.measure_clock(4)
        setup += ['movi a2, 1', 's32i a2, a8, 8', 'j done',
                  'app: movi a3, 0', 's32i a3, a13, 16', 'memw',
                  'movi a3, 3', 's32i a3, a13, 0', 'memw', 'waiti 0']
        props = ['cost-clock-scaling=on', 'cost-sram-ns=4']
        fast, slow = self.execute(['nop'] * 2, props, setup=setup,
                                  globals=self.cache_rates, app_cpu=True)
        self.assertAlmostEqual(slow / fast, 3, delta=.005)

    def test_masked_turn(self):
        # PRO releases APP before publishing a word. APP samples it once.
        # Reprogramming CCOMPARE0 forces another exit inside the short turn.
        def observed(machine, ps, timer=False, loops=50):
            setup = ['movi a13, 0x600c0000', 'rsr a2, PRID',
                     'bbsi a2, 13, app', f'movi a2, {ps}', 'wsr a2, PS',
                     'rsync', 'movi a3, 2', 's32i a3, a13, 0', 'memw']
            if timer:
                setup += ['rsr a3, CCOUNT', 'addi a3, a3, 80',
                          'wsr a3, CCOMPARE0', 'rsync']
            setup += [f'movi a3, {loops}', 'spin: addi a3, a3, -1',
                      'bnez a3, spin', 'movi a2, 42']
            if timer:
                # The timer must have fired while APP was waiting.
                setup += ['rsr a3, INTERRUPT', 'bbsi a3, 6, publish',
                          'movi a2, 1']
            setup += ['publish: s32i a2, a6, 0', 'memw', 'j done',
                      'app: l32i a3, a6, 0', 's32i a3, a8, 0', 'memw',
                      'movi a2, 1', 's32i a2, a8, 4', 'j done']
            return self.execute(['nop'], setup=setup, machine=machine,
                                app_cpu=True)[0]

        for machine in ('eego_a4', 'sticky'):
            with self.subTest(machine=machine):
                self.assertEqual(observed(machine, 0), 0)
                self.assertEqual(observed(machine, 3), 42)
                self.assertEqual(observed(machine, 0x10, timer=True), 42)
                # A long masked loop cannot lock out the other CPU.
                self.assertEqual(observed(machine, 3, loops=1800), 0)
        for machine in ('x4pro', 'picco'):
            with self.subTest(machine=machine):
                self.assertEqual(observed(machine, 3), 0)

    def test_masked_spin_wait(self):
        # PRO cannot finish until APP signals it. APP must run soon enough
        # to break the spin, but must not get a full turn before PRO replies.
        setup = [
            'rsr a2, PRID', 'bbsi a2, 13, app',
            'rsil a2, 3', 'movi a13, 0x600c0000',
            'movi a3, 2', 's32i a3, a13, 0', 'memw',
            'poll: l32i a3, a6, 0', 'beqz a3, poll',
            'movi a3, 42', 's32i a3, a6, 4', 'memw', 'j done',
            'app: movi a3, 1', 's32i a3, a6, 0', 'memw',
            'movi a3, 200', 'delay: addi a3, a3, -1', 'bnez a3, delay',
            'l32i a3, a6, 4', 's32i a3, a8, 0', 'memw',
            'movi a3, 1', 's32i a3, a8, 4', 'j done',
        ]
        for machine in ('eego_a4', 'sticky'):
            with self.subTest(machine=machine):
                self.assertEqual(self.execute(['nop'], setup=setup,
                                              machine=machine, app_cpu=True),
                                 [42])

    def test_masked_wait_timeout(self):
        # After several ms masked, APP should have a full turn to sample
        # before PRO replies. Synchronize once with both CPUs unmasked,
        # then force a timer exit just before PRO publishes another word.
        setup = [
            'rsr a2, PRID', 'bbsi a2, 13, app',
            'rsil a2, 3', 'movi a13, 0x600c0000',
            'movi a3, 2', 's32i a3, a13, 0', 'memw',
            'poll: l32i a3, a6, 0', 'beqz a3, poll',
            'movi a3, 42', 's32i a3, a6, 4', 'memw',
            'rsil a2, 0', 'movi a3, 1', 's32i a3, a6, 8', 'memw',
            'sync: l32i a3, a6, 12', 'beqz a3, sync',
            'rsil a2, 3', 'movi a3, 1', 's32i a3, a6, 16', 'memw',
            'rsr a3, CCOUNT', 'addi a3, a3, 80', 'wsr a3, CCOMPARE0',
            'rsync', 'movi a3, 50', 'delay: addi a3, a3, -1',
            'bnez a3, delay', 'movi a3, 42', 's32i a3, a6, 20', 'j done',
            'app: movi a3, 80000', 'spin: addi a3, a3, -1', 'bnez a3, spin',
            'movi a3, 1', 's32i a3, a6, 0', 'memw',
            'movi a3, 200', 'wait1: addi a3, a3, -1', 'bnez a3, wait1',
            'l32i a3, a6, 4', 's32i a3, a8, 0', 'memw',
            'wait2: l32i a3, a6, 8', 'beqz a3, wait2',
            'movi a3, 1', 's32i a3, a6, 12', 'memw',
            'wait3: l32i a3, a6, 16', 'beqz a3, wait3',
            'l32i a3, a6, 20', 's32i a3, a8, 4', 'memw',
            'movi a3, 1', 's32i a3, a8, 8', 'j done',
        ]
        for machine in ('eego_a4', 'sticky'):
            with self.subTest(machine=machine):
                self.assertEqual(self.execute(['nop', 'nop'], setup=setup,
                                              machine=machine, app_cpu=True),
                                 [0, 42])

    def test_clock_change_across_deep_sleep(self):
        # Warm at 240 MHz and switch to 160 immediately before sleep.
        # A timer wake resets to 80 MHz. Switch back to 160 after wake.
        setup = ['movi a13, 0x600c0010', 'movi a14, 0x60008000',
                 'movi a15, 0x50000000', 'l32i a2, a14, 0x38',
                 'extui a2, a2, 0, 6', 'beqi a2, 5, wake',
                 'movi a3, 2', 's32i a3, a13, 0', 'memw']
        setup += self.measure_clock(0)
        setup += ['s32i a5, a15, 0', 'movi a2, 0x80000000',
                  's32i a2, a14, 0x90', 'movi a3, 13600',
                  's32i a3, a14, 4', 'movi a3, 0x10000',
                  's32i a3, a14, 8', 'movi a3, 0x40000',
                  's32i a3, a14, 0x3c', 'movi a3, 1',
                  's32i a3, a13, 0', 'memw', 's32i a2, a14, 0x18',
                  'waiti 0', 'j done', 'wake: l32i a5, a15, 0',
                  's32i a5, a8, 0']
        setup += self.measure_clock(4)
        setup += ['movi a3, 1', 's32i a3, a13, 0', 'memw']
        setup += self.measure_clock(8)
        setup += ['movi a2, 1', 's32i a2, a8, 12', 'j done']
        props = ['cost-clock-scaling=on', 'cost-sram-ns=4']
        fast, reset, mid = self.execute(['nop'] * 3, props, setup=setup,
                                        globals=self.cache_rates)
        self.assertAlmostEqual(reset / fast, 3, delta=.005)
        self.assertAlmostEqual(mid / fast, 1.5, delta=.005)

    def test_single_instruction_blocks_and_cost_bounds(self):
        for single in [False,True]:
            values=self.execute(['quou a11, a11, a12'],['cost-sram-ns=255','cost-div=255'],single=single)
            self.assertAlmostEqual(values[0],163200,delta=100)
