/* When a boot is finished, decided as the Rust core decides it
   (core/src/script/readiness.rs). Firmware with a profile in
   eink-qemu/profiles is followed by its log: CrossPoint's boot milestones
   (completed panel refreshes, or in a book it boots into the reader's first
   page, then its memory report; Running a while after Home for a fork that
   never reports), a card it could not mount, a panel
   wait that ran out because the display never answered (firmware for
   another board), and the stock X4 Pro firmware's wait for Power. Any other firmware
   is ready once its screen has been quiet for 5 s after an update of this
   boot, as long as the ROM is not rebooting it in a loop. ROM messages about
   an image it cannot boot are reported at once. Both front ends feed it the
   console lines and screen updates and app.ts ticks it;
   tests/test_readiness.mjs drives it with a fake clock. */
import crosspoint from '../../profiles/crosspoint.json' with { type: 'json' };
import seeed from '../../profiles/seeed.json' with { type: 'json' };
import globalA4 from '../../profiles/eego-global.json' with { type: 'json' };
import stock from '../../profiles/xteink-stock.json' with { type: 'json' };

const refreshDone = new RegExp(crosspoint.ready.refresh_done);
const memoryReport = new RegExp(crosspoint.ready.report);
const sdFailure = new RegExp(crosspoint.ready.sd_failed);
const powerWait = new RegExp(stock.ready.power_wait);
// The screen it enters; a book's reader is drawn when its first page is, not after Home's refreshes.
const activity = new RegExp(crosspoint.ready.activity);
const readerActivity = new RegExp(crosspoint.ready.reader_activity);
// Entering a reader, in a line release builds keep (they drop the activity and page lines).
const readerEntered = new RegExp(crosspoint.ready.reader_entered);
const pageDrawn = new RegExp(crosspoint.ready.page_drawn);
// A panel wait and how long it took, in guest time: one that ran out is not a refresh.
const panelWait = new RegExp(crosspoint.ready.panel_wait);
/** Host time from CrossPoint's Home to "Running" when no memory report comes. */
const SETTLE_MS = 5000;
// ESP-IDF's ROM or second-stage bootloader refusing the image.
const bootFailure = /No bootable app partitions|invalid segment length|Image hash failed|Failed to verify app image|invalid magic byte|Checksum failure|ota data partition invalid and no factory/;
/** Quiet screen (and no new ROM banner) for this long makes firmware without a profile ready. */
export const QUIET_MS = 5000;
// A later release may rename its UI marker. Allow a longer quiet screen to finish boot.
const MISSING_MARKER_QUIET_MS = 120_000;

export class Readiness {
  /** Seconds from boot to the Home screen (CrossPoint), or to the last screen
      update before the screen went quiet (other firmware), once ready. */
  bootSeconds: number | null = null;
  private milestones = 0;
  private lastDrawAt = 0;
  private startedAt = 0;
  private sdFailed = false;
  /** Seen CrossPoint's refresh lines: its rules decide, not the quiet screen. Kept across resets. */
  private crosspoint = false;
  private lastRomAt: number | null = null;
  /** The last screen update of this boot. */
  private lastScreenAt: number | null = null;
  /** A static splash can outlast QUIET_MS. Ignore it until the UI starts drawing. */
  private beforeDraw: { before_draw: string; skip_first_draw_if?: string } | null = null;
  private skipFirstDraw = false;
  private possibleGuide = false;
  /** After a reset: nothing counts until the new boot's ROM banner. */
  private awaitRom = false;
  private restarts = 0;
  /** This boot is held at the stock firmware's power gate: its screen is quiet because the device is off. */
  private powerWait = false;
  /** Ready, or a card it cannot mount, has been said for this boot. */
  private decided = false;
  /** CrossPoint's Home without a memory report has been said to run. */
  private settled = false;
  /** When CrossPoint's Home was drawn. */
  private homeAt: number | null = null;
  /** This boot went into a book's reader, and when its first page was drawn. */
  private inReader = false;
  private pageAt: number | null = null;
  /** A memory report came in this boot. */
  private reported = false;
  private failed = false;
  private readonly status: (text: string) => void;
  private readonly device: () => string;
  private readonly timing: () => string;
  private readonly now: () => number;

  /** `device` names the board ("X3"), `timing` the mode ("Accurate timing"). */
  constructor(status: (text: string) => void, device: () => string, timing: () => string, now: () => number = () => performance.now()) {
    this.status = status;
    this.device = device;
    this.timing = timing;
    this.now = now;
  }

  /** The device boots afresh: Start (other firmware, perhaps), or with
      `reset` a Reset or a changed card, where the firmware is the same and
      what came before the new boot's ROM banner no longer counts. */
  restart(reset = false) {
    this.newBoot();
    this.restarts = 0;
    this.failed = false;
    this.startedAt = this.now();
    this.lastRomAt = null;
    this.awaitRom = reset;
    if (!reset) this.crosspoint = false;
  }

  /** A page that attaches to a session already running (a reloaded
      WebView): its boot is over; the next reboot counts. */
  resume() {
    this.restart();
    this.decided = true;
    this.lastRomAt = this.now();
  }

  private newBoot() {
    this.milestones = 0;
    this.lastDrawAt = 0;
    this.bootSeconds = null;
    this.sdFailed = false;
    this.lastScreenAt = null;
    this.beforeDraw = null;
    this.skipFirstDraw = false;
    this.possibleGuide = false;
    this.powerWait = false;
    this.decided = false;
    this.settled = false;
    this.homeAt = null;
    this.inReader = false;
    this.pageAt = null;
    this.reported = false;
  }

  /** The run ended: nothing more is said about it. */
  stop() {
    this.decided = true;
  }

  private prefix() { return `${this.device()} · ${this.timing()}`; }

  feed(lines: string[]) {
    for (const line of lines) {
      if (this.awaitRom) {
        if (!line.startsWith('ESP-ROM:')) continue;
        // The new boot starts here.
        this.awaitRom = false;
        this.startedAt = this.now();
      }
      if (line.startsWith('ESP-ROM:')) {
        if (this.milestones || this.lastRomAt !== null) {
          // The guest rebooted (a crash, a firmware reset, a wake from deep sleep): count again.
          this.restarts++;
          this.newBoot();
          this.startedAt = this.now();
          const loop = this.restarts > 2 ? ` (rebooted ${this.restarts} times: a boot loop?)` : '';
          if (!this.failed) this.status(`${this.prefix()} · Restarting…${loop}`);
        }
        this.lastRomAt = this.now();
      }
      const project = line.split('app_init: Project name:', 2)[1]?.trim();
      if (project) {
        this.beforeDraw = [seeed, globalA4].find(p => p.detect.project === project)?.ready ?? null;
      }
      // On the unbound Seeed the first update after "UI ready" still draws the progress bar.
      if (this.beforeDraw?.skip_first_draw_if && line.includes(this.beforeDraw.skip_first_draw_if)) {
        this.skipFirstDraw = true;
      }
      if (this.beforeDraw && line.includes(this.beforeDraw.before_draw)) {
        this.beforeDraw = null;
        this.lastScreenAt = null;
      }
      const refused = bootFailure.exec(line);
      if (refused && !this.failed) {
        this.failed = true;
        this.status(`${this.device()} · The ROM cannot boot this image: ${refused[0]}`);
      }
      if (this.failed) continue;
      const wait = panelWait.exec(line);
      if (wait && Number(wait[1]) >= crosspoint.ready.wait_ran_out_ms) {
        // Not a refresh: nothing was drawn. The display never answered, as
        // when firmware for one board drives another's panel.
        this.failed = true;
        this.status(`${this.device()} · The display did not answer the firmware (a ${Math.round(Number(wait[1]) / 1000)} s wait ran out) · is this firmware for this device?`);
        continue;
      }
      if (sdFailure.test(line)) this.sdFailed = true;
      // Stock X4 Pro firmware powers itself off unless Power is still held when its app starts.
      if (powerWait.test(line) && this.bootSeconds === null) {
        this.powerWait = true;
        this.status(`${this.device()} is off · hold Power (P) for about 3 s to turn it on`);
      }
      if (/main_task: Returned from app_main\(\)/.test(line) && this.bootSeconds === null && !this.decided) {
        this.status(`${this.prefix()} · Firmware running`);
      }
      const entered = this.decided ? null : activity.exec(line);
      if (entered) {
        this.crosspoint = true;
        if (readerActivity.test(entered[1])) this.inReader = true;
      }
      if (!this.decided && readerEntered.test(line)) {
        this.crosspoint = true;
        this.inReader = true;
      }
      if (!this.decided && this.pageAt === null && pageDrawn.test(line)) {
        // A page drawn while booting: it booted into a book (also without the activity line).
        this.crosspoint = true;
        this.inReader = true;
        this.pageAt = this.now();
        this.bootSeconds = (this.pageAt - this.startedAt) / 1000;
        if (!this.sdFailed) {
          if (this.reported) this.decided = true;
          this.status(`${this.prefix()} · ${this.reported ? 'Ready · ' : ''}first page drawn in ${this.bootSeconds.toFixed(2)} s${this.reported ? '' : ' · finishing startup…'}`);
        }
      }
      if (refreshDone.test(line)) {
        this.crosspoint = true;
        this.lastDrawAt = this.now();
        // In a reader these refreshes draw its first page, not Home.
        if (++this.milestones === crosspoint.ready.milestones && !this.inReader) {
          this.homeAt = this.lastDrawAt;
          this.bootSeconds = (this.lastDrawAt - this.startedAt) / 1000;
          if (!this.sdFailed) this.status(`${this.prefix()} · Home drawn in ${this.bootSeconds.toFixed(2)} s · finishing startup…`);
        }
      }
      if (memoryReport.test(line) && !this.decided) {
        this.reported = true;
        if (this.sdFailed) {
          this.decided = true;
          this.status(`${this.device()} · The firmware could not mount the SD card · check it in the SD card panel`);
        } else if (this.inReader) {
          // Ready once its first page is drawn (here, or when the page comes).
          if (this.pageAt !== null) {
            this.decided = true;
            this.status(`${this.prefix()} · Ready · first page drawn in ${this.bootSeconds!.toFixed(2)} s`);
          }
        } else if (this.bootSeconds !== null) {
          this.decided = true;
          this.status(`${this.prefix()} · Ready · Home drawn in ${this.bootSeconds.toFixed(2)} s`);
        } else if (this.milestones && this.now() - this.lastDrawAt > crosspoint.ready.quiet_after_draw_s * 1000) {
          // Firmware that resumes a book or an app draws fewer full refreshes
          // than a boot to Home; once the screen is quiet and it reports in, it runs.
          this.decided = true;
          this.status(`${this.prefix()} · Ready`);
        }
      }
    }
  }

  /** The panel shows something new (the backends skip blank frames). */
  screen(blank = false) {
    // A blank panel (before the firmware draws, mid-flash) is not a finished
    // boot: it drops the quiet-screen candidate until something is drawn.
    if (this.awaitRom) return;
    // The final progress frame can arrive just before the UI marker.
    // In that case the first frame after it is already the language page.
    this.possibleGuide = !this.beforeDraw && this.skipFirstDraw;
    if (this.possibleGuide) this.skipFirstDraw = false;
    this.lastScreenAt = blank ? null : this.now();
  }

  /** Called every second or so: decides a quiet screen, which no event marks. */
  tick() {
    if (this.decided || this.failed || this.awaitRom || this.powerWait) return;
    const now = this.now();
    if (this.crosspoint) {
      // Home (or a book's first page) was drawn a while ago and no memory
      // report came: a CrossPoint fork that does not report. It runs ([MEM]
      // can still make it Ready).
      const drawnAt = this.inReader ? this.pageAt : this.homeAt;
      if (drawnAt !== null && !this.settled && !this.sdFailed && now - drawnAt >= SETTLE_MS) {
        this.settled = true;
        this.status(`${this.prefix()} · Running · ${this.inReader ? 'first page' : 'Home'} drawn in ${this.bootSeconds!.toFixed(2)} s`);
      }
      // A reader that logs no page line: long quiet.
      if (this.inReader && this.pageAt === null && this.milestones && !this.sdFailed
        && now - this.lastDrawAt >= crosspoint.ready.report_wait_s * 1000) {
        this.decided = true;
        this.status(`${this.prefix()} · Ready`);
      }
      return;
    }
    if (this.lastScreenAt === null) return;
    const quietNeeded = this.beforeDraw ? MISSING_MARKER_QUIET_MS : this.possibleGuide ? 20_000 : QUIET_MS;
    if (now - this.lastScreenAt < quietNeeded || (this.lastRomAt !== null && now - this.lastRomAt < QUIET_MS)) return;
    this.decided = true;
    this.bootSeconds = Math.max(0, this.lastScreenAt - this.startedAt) / 1000;
    this.status(`${this.prefix()} · Ready · screen settled ${this.bootSeconds.toFixed(2)} s after boot`);
  }
}
