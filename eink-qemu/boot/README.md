# Boot assets

`mkflash.py` (and the CLI, the desktop app and the browser page) use these
assets to compose release apps into 16 MiB flash images (32 MiB for Sticky).
The bootloaders were taken from CrossPoint's build, which uses the stock Arduino-ESP32
bootloaders and partition table, so they suit any app built for that layout.
No firmware app is included. Composition needs
only Python 3; PlatformIO and esptool are needed only to regenerate bootloaders.

## Bootloaders

Both binaries are ESP-IDF second-stage bootloaders, licensed Apache-2.0
([license text](LICENSE)), distributed in pioarduino's packages:

- Platform `platform-espressif32` 55.03.311.
- `framework-arduinoespressif32` 3.3.11 (Arduino package metadata says
  LGPL-2.1-or-later; the ESP-IDF bootloaders are Apache-2.0).
- `framework-arduinoespressif32-libs` 5.5.5+sha.b774170ff46, from
  `espressif/esp32-arduino-lib-builder`.
- Conversion tool: esptool 5.3.0.

ELFs, relative to `~/.platformio/packages/framework-arduinoespressif32-libs/`:

| Output | Input ELF | Bytes | Output SHA256 |
| --- | --- | ---: | --- |
| bootloader-esp32c3.bin | esp32c3/bin/bootloader_dio_80m.elf | 18688 | `46893df6619f0c7d7689fa309e76551e964e3d83d68c38ccb3e52ed8c3537226` |
| bootloader-esp32s3.bin | esp32s3/bin/bootloader_dio_80m.elf | 18720 | `15f88ae11793eddc5b7e1f770fba54b10a6f59809c14d7c51cfbf0db8d2fa3ca` |

Input ELF SHA256:

```text
C3 1304c8822867eae5c177ad810d6672f9e7ae4108251d3a9f0ee89e412041c1fb
S3 7695a6106ab080db7162b521fad8267f1c7dc2ce10ed4a30b610eb961f94341a
```

Exact conversion commands, from the repository root:

```sh
python3 -m esptool --chip esp32c3 elf2image --flash-mode dio --flash-freq 80m --flash-size 16MB -o eink-qemu/boot/bootloader-esp32c3.bin ~/.platformio/packages/framework-arduinoespressif32-libs/esp32c3/bin/bootloader_dio_80m.elf
python3 -m esptool --chip esp32s3 elf2image --flash-mode dio --flash-freq 80m --flash-size 16MB -o eink-qemu/boot/bootloader-esp32s3.bin ~/.platformio/packages/framework-arduinoespressif32-libs/esp32s3/bin/bootloader_dio_80m.elf
```

`regen.sh` runs these commands. `PLATFORMIO_PACKAGES_DIR` and `PYTHON` override
its package root and interpreter. Install the versions above to reproduce the
hashes; a newer package can contain different ELFs.

The recipe follows `tools/pioarduino-build.py:get_bootloader_image` and
`generate_bootloader_image`, with mode/frequency helpers in the platform's
`builder/main.py`. CrossPoint's base sets `board_build.flash_mode=dio` and
`board_upload.flash_size=16MB`; both boards default to 80 MHz flash. The X4 Pro
`esp32-s3-devkitc1-n16r8` environment sets `board_build.arduino.memory_type=dio_opi`.
Its octal PSRAM does not select the octal-flash bootloader. The C3 output was
compared byte for byte with CrossPoint's `.pio/build/default/bootloader.bin`.

## Partition table and NVS

`partitions.csv` is copied from `crosspoint-reader/crosspoint-reader` release
1.6.5, commit `93e98bb78702e29868a16a13b80c40e6b36ccdff`, with a provenance
comment added. It is MIT-licensed ([license text](LICENSE.partitions)). The
Sticky uses this table on its larger flash. The generated 3072-byte binary has
SHA256 `bd0f7954aca2ef7d925ee21aaa1f3dc8822d1d6ce5cbbd26a135e5886bfff6ce`,
matching `.pio/build/default/partitions.bin` byte for byte. It is, entry for
entry, Arduino-ESP32's `tools/partitions/default_16MB.csv`; firmware with
another layout passes its own table with `--partitions`.

The composer adds the ESP-IDF MD5 record and erased padding itself. It preserves
the app bytes. With this default layout, the bootloader selects app0 from erased
OTA metadata.
For a CrossPoint X3 app (one that carries its `cphw` and `dev_det` strings,
per `eink-qemu/profiles/crosspoint.json`), `mknvs.py` seeds `cphw/dev_det=2`
into the NVS partition: this represents an X3 whose hardware type is already
cached and avoids CrossPoint 1.6.5's first-boot Wire lock deadlock.
Other standalone apps keep NVS erased.

Build directories supply their own bootloader and table. The app normally goes to
ESP-IDF's boot-default slot (the factory partition, else the lowest OTA slot);
its table entry bounds the app size.
`--machine` checks the detected chip and rejects a mismatch. A full dump
passes through unchanged. With an explicit board, its header is also checked.
Short merged images keep their own partition table and are padded with
`0xff` up to the board capacity. Inputs over 16 MiB require Sticky.

Run `python3 -m unittest eink-qemu.tests.test_mkflash`. The optional full-image
comparison uses `CROSSPOINT_RELEASE_APP` and `CROSSPOINT_REFERENCE_FLASH` paths
and skips when either input is absent.

## Picco app images

`--machine picco` selects `partitions-picco.csv`. Its first four records match
Picco build 2920's OTA layout validator: NVS at `0x9000` (48 KiB), OTA metadata
at `0x15000` (8 KiB), `safeboot` at `0x20000` (768 KiB), and OTA app at
`0xE0000` (`0xE70000` bytes). The app is copied unchanged. A valid OTA sequence
selects it instead of the erased recovery slot; recovery firmware is not
included or synthesized.

The firmware mounts LittleFS using the label `spiffs`. The composer provisions
the remaining `0xB0000` bytes at `0xF50000` for it. This is a simulator choice;
the original filesystem partition bounds are not present in the supplied app.
Picco NVS is initially erased, and the bundled ESP32-S3 bootloader is reused.

## EEGOREAD A4

`partitions-eego-a4.csv` reproduces the Chinese 1.3.2 factory partition
table at `0x8000`. Its two `0x770000`-byte OTA slots fit both the 1.3.6
release app and CrossPoint. The composer initializes both OTA sectors as in
the factory image (Arduino `boot_app0.bin`). With both sectors erased, the
1.3.6 app failed its flash initialization assertion in QEMU.

At launch, the native tools check the active app for the global project
name in `profiles/eego-global.json`, then both Chinese markers in
`profiles/eego-china.json`. Global firmware uses five-point calibration,
Chinese firmware uses linear mapping and CrossPoint uses the fitted default.
Pass `-global gslx680.touch-map=fitted|linear|five-point` to override it.
The China builds also expect the older ADC battery circuit. Their profile
adds `gauge=adc` to the machine for SD access. To test the newer circuit,
pass `-machine gauge=cw2015` as extra QEMU arguments. The CLI spelling is
`--qemu-arg=-machine --qemu-arg=gauge=cw2015`. An explicit gauge choice
leaves automatic touch calibration in place.

The [international installer](https://flash.eegoread.com/) serves
[V1.2.0 as gzip](https://flash.eegoread.com/firmware-b63e78b9afd2ab99088e0614f4ae5ced848708332a6f3d929f580b7387d51e61.bin.gz).
The decompressed file is 15,578,660 bytes and matches the installer SHA-256
`b63e78b9afd2ab99088e0614f4ae5ced848708332a6f3d929f580b7387d51e61`.
Pass that merged file as-is. Its OTA slots start at `0x10000` and `0x510000`,
each `0x500000` bytes. Fonts occupy `0x4e0000` bytes at `0xa10000`.
NVS, OTA metadata, SPIFFS and coredump have the same locations and sizes as
in the Chinese layout. Extracting only the app would lose the fonts.

## reTerminal Sticky

CrossPoint uses the bundled S3 bootloader and default 16 MB table on a
32 MiB device. The upper half is initially erased. Seeed's merged firmware
includes its own 32 MB layout, with app0 at `0x90000` and user storage at
`0x15c0000`. Use `--no-seed` with `mkflash.py`, `eink-qemu flash` or
`eink-qemu run` to leave the first-run guide enabled. Only a matching
Seeed release in the boot slot with erased NVS and an empty record area
at `0x8c00` receives the profile
setting `UserCfg/bind_state=1` (u8). This simulates completed setup locally.
The composer records `offline=1` so launchers keep Wi-Fi off even after
a full dump is saved and reopened.
