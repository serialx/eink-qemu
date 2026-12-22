const keyboard: Record<string, string> = {
  Backspace: 'Back', Escape: 'Back', Enter: 'Confirm', NumpadEnter: 'Confirm', ArrowLeft: 'Left', ArrowRight: 'Right',
  ArrowUp: 'Up', ArrowDown: 'Down', KeyP: 'Power', Home: 'Home',
};
const keyHints: Record<string, string> = {
  Back: 'Esc / Backspace', Confirm: 'Enter', Left: '←', Right: '→', Up: '↑', Down: '↓', Power: 'P', Home: 'Home',
};

export function forwardKeyboard(event: KeyboardEvent, target: EventTarget) {
  if (!event.isTrusted) return; // Backend-generated device events go to SDL.
  const forwarded = new KeyboardEvent(event.type, event);
  target.dispatchEvent(forwarded);
  // Even rejected shortcuts must not reach SDL through a second route.
  event.stopImmediatePropagation();
  if (forwarded.defaultPrevented) event.preventDefault();
}

// Capture keyup before a newly focused control can consume it. Shortcuts and
// focused buttons share a physical code, independent of the current target.
export function releaseKeyboardKey(event: KeyboardEvent, held: Map<string, Set<string>>,
  press: (name: string, owner: string, down: boolean) => void) {
  const owner = `keyboard:${event.code}`;
  for (const [name, owners] of held) {
    if (!owners.has(owner)) continue;
    event.preventDefault();
    press(name, owner, false);
  }
}

export function keyboardKey(machine: string | null, code: string): string | undefined {
  if ((machine === 'x4pro' || machine === 'eego_a4') && (code === 'Escape' || code === 'KeyH')) return 'Home';
  if (machine === 'sticky' || machine === 'eego_a4') {
    if (machine === 'sticky' && (code === 'Enter' || code === 'NumpadEnter')) return 'Power';
    if (!['ArrowUp', 'ArrowDown', 'KeyP'].includes(code) && !(machine === 'eego_a4' && code === 'Home')) return;
  }
  if (machine === 'x4c' && code === 'Home') return;
  return keyboard[code];
}

export function keyHint(machine: string, name: string): string {
  if (machine === 'sticky' && name === 'Power') return 'P / Enter';
  return (machine === 'x4pro' || machine === 'eego_a4') && name === 'Home' ? 'Esc / H / Home' : keyHints[name];
}

export function keyTitle(machine: string, name: string): string {
  const title = `${keyLabel(machine, name)} (${keyHint(machine, name)})`;
  if (name === 'Power') return `${title} · P holds Power while the key is down; hold for a long press (many firmwares sleep or power off)`;
  const front = ['x3', 'x4', 'x4c'].includes(machine) ? ['Back', 'Confirm', 'Left', 'Right'].indexOf(name) : -1;
  return front >= 0 ? `${title} · front key ${front + 1} of 4, from the left` : title;
}

export function keyboardHint(machine: string): string {
  if (machine === 'sticky') return 'Keyboard: ↑ ↓ · P / Enter for AI / Power · hold for a long press · touch the screen';
  return ['x3', 'x4', 'x4c'].includes(machine) ? 'Keyboard: arrows · Enter · Esc / Backspace · hold P for a long press'
    : machine === 'picco' ? 'Keyboard: ↑ ↓ · hold P for a long press · touch the screen'
    : 'Keyboard: ↑ ↓ · Esc / H / Home · hold P for a long press · touch the screen';
}

export function keyLabel(machine: string, name: string) {
  return machine === 'sticky' && name === 'Power' ? 'AI / Power' : name;
}

export function keyLayout(machine: Machine) {
  if (machine === 'x4c') return [
    ...['Back', 'Confirm', 'Left', 'Right'].map(name => ({ name, edge: 'front' })),
    { name: 'Power', edge: 'right' }, { name: 'Up', edge: 'left' }, { name: 'Down', edge: 'right' },
    { name: 'Reset', edge: 'top' },
  ];
  if (machine === 'sticky' || machine === 'eego_a4') return [
    { name: 'Power', edge: machine === 'sticky' ? 'right' : 'top' },
    { name: 'Up', edge: 'right' }, { name: 'Down', edge: 'right' },
    machine === 'sticky' ? { name: 'Reset', edge: 'bottom' } : { name: 'Home', edge: 'front' },
  ];
  const names = ['x3', 'x4'].includes(machine) ? ['Back', 'Confirm', 'Up', 'Down', 'Left', 'Right', 'Power']
    : machine === 'picco' ? ['Up', 'Down', 'Power'] : ['Home', 'Up', 'Down', 'Power'];
  return names.map(name => ({ name, edge: 'row' }));
}

/** The live page and the layout preview share the same controls. */
export function renderKeys(machine: Machine, bind?: (button: HTMLButtonElement, name: string) => void) {
  const keys = document.getElementById('keys')!;
  keys.replaceChildren();
  keys.dataset.machine = machine;
  const layout = keyLayout(machine);
  document.querySelector(layout[0].edge === 'row' ? '.stage' : '.bezel')!.append(keys);
  document.getElementById('key-hint')!.textContent = keyboardHint(machine);
  for (const { name, edge } of layout) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = keyLabel(machine, name);
    button.dataset.key = name;
    button.dataset.edge = edge;
    if (name === 'Reset') {
      button.title = machine === 'x4c' ? 'Reset button · restart the board' : 'Reset pinhole · restart the board';
      button.addEventListener('click', () => document.getElementById('reset')!.click());
    } else {
      button.title = keyTitle(machine, name);
      button.dataset.kbd = machine === 'x4c' && name === 'Back' ? 'Esc' : keyHint(machine, name);
      if (edge !== 'row') {
        const shortcuts: Record<string, string> = {
          Back: 'Escape Backspace', Confirm: 'Enter', Left: 'ArrowLeft', Right: 'ArrowRight',
          Up: 'ArrowUp', Down: 'ArrowDown', Home: 'Escape H Home', Power: machine === 'sticky' ? 'P Enter' : 'P',
        };
        button.setAttribute('aria-keyshortcuts', shortcuts[name]);
      }
      bind?.(button, name);
    }
    keys.append(button);
  }
}
