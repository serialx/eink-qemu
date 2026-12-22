# Firmware profiles

eink-qemu emulates the hardware and assumes nothing about the firmware
beyond ESP-IDF: the ROM and bootloader messages, crash reports, the
`I (1234) tag:` log format and the heap allocator. Everything it knows
about one particular firmware lives here, as data that every front end
reads (the Rust core behind the CLI and desktop app, and the web page):

- `crosspoint.json`: CrossPoint Reader and its forks. The log lines that
  mark a finished boot (three completed refreshes, then a periodic memory
  report; booting into a book, the reader's first page instead: `activity`,
  `reader_activity`, `page_drawn`), its own error and warning lines, its
  measurements (page render times, memory reports), the functions that only
  wrap an allocation (`trace.allocation_wrappers`: an allocation's site is
  their caller), and the NVS entry its X3 build expects. The NVS entry is
  written only into images that contain its strings
  (`detect.image_strings`).
- `xteink-stock.json`: the stock firmware's boot gate, so a run that
  waits on it can say why.

The S3 `detect.board_markers` in the CrossPoint and Xteink profiles identify
renamed files. The active app must contain exactly one marker. CrossPoint’s
combined C3 release reports X4 on both X3 and X4, so it has no marker here.

`x4c.json` describes the unit’s factory settings independently of firmware.
Erased NVS gets `hw_calib/screenType`. In an existing partition only a
live panel entry and its checksum can change.

Firmware without a profile still boots, runs scripts, takes screenshots
and heap snapshots: a boot counts as ready once the screen has been quiet
for a few seconds, and the emulator's own counters (screen updates, panel
refreshes) stand in for the firmware's measurements.

Patterns are regular expressions in the common subset of Rust's `regex`
and JavaScript (no look-around, no backreferences).
