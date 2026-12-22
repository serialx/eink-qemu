#!/bin/sh
# Boot a flash image. X4CONSOLE=usb|uart0 overrides the firmware log source.
# usage: eink-qemu/run.sh flash.bin [sd.img] [extra qemu args...]
# The record wins over filename hints. Chip defaults: ESP32-S3 -> x4pro,
# ESP32-C3 -> x3. X4MACHINE=x3|x4|x4pro|x4c|picco|eego_a4|sticky overrides filename hints.
# X4PANEL selects the display on X4 and Sticky (default ssd1677) and X4 Pro and X4 Classic (default uc8279-68).
# Wi-Fi: "PICSimLabWifi" uses NAT, forwarding host port 8080 to guest port 80.
#   X4WIFI_MODE=bridge opts into LAN bridging; X4BR selects the interface.
#   Bridge defaults: Linux br0, macOS en0, Windows TAP adapter eink-qemu.
#   X4NET overrides networking; see EINK-QEMU.md for bridge host setup.
# Monitor: unix socket /tmp/eink-qemu-mon.sock (HMP). GDB: add "-s -S".
set -e
here=$(cd "$(dirname "$0")/.." && pwd)
img=$1; sd=${2:-sd.img}; shift; [ $# -gt 0 ] && shift
inspection=$(python3 "$here/eink-qemu/touchmap.py" --inspect "$img") || exit 2
offline=${inspection%%:*}
settings=${inspection#*:}
panel=${settings%%:*}
machine_args=${settings#*:}
machine=${machine_args%%,*}
[ -f "$sd" ] || python3 "$here/eink-qemu/mksd.py" "$sd"
# QEMU writes to the flash image (NVS, OTA data); run a copy to keep the source clean.
rm -f "$img.run"
cp "$img" "$img.run"
chmod u+w "$img.run"
icount_shift=0
if [ "$machine" = x3 ] || [ "$machine" = x4 ]; then
  qemu=$here/build/qemu-system-riscv32
  echo "eink-qemu: $machine (ESP32-C3); keys: arrows, Enter, Backspace, P" >&2
else
  qemu=$here/build/qemu-system-xtensa
  [ "$machine" != picco ] || icount_shift=2
fi
# release archives have the binaries in bin/ instead of build/
[ -x "$qemu" ] || qemu=$here/bin/${qemu##*/}
if [ "${X4NET+x}" = x ]; then
  set -- $X4NET "$@"
  echo "eink-qemu: Wi-Fi configured by X4NET" >&2
elif [ "$offline" = 1 ]; then
  set -- -nic none "$@"
else
  mode=${X4WIFI_MODE:-nat}
  # Preserve the original X4BR opt-in; an explicit mode takes precedence.
  if [ -z "${X4WIFI_MODE+x}" ] && [ -n "${X4BR:-}" ]; then mode=bridge; fi
  case "$mode" in
  nat)
    nic='user,model=esp32_wifi,hostfwd=tcp::8080-:80'
    echo 'eink-qemu: Wi-Fi NAT (guest port 80 at localhost:8080)' >&2
    ;;
  bridge)
    # Commas inside QEMU option values are doubled; spaces stay in one argument.
    case "$(uname -s)" in
      Darwin)
        bridge=${X4BR:-en0}
        nic="vmnet-bridged,ifname=$(printf '%s' "$bridge" | sed 's/,/,,/g'),model=esp32_wifi"
        ;;
      MINGW*|MSYS*|CYGWIN*)
        bridge=${X4BR:-eink-qemu}
        nic="tap,ifname=$(printf '%s' "$bridge" | sed 's/,/,,/g'),model=esp32_wifi"
        ;;
      *)
        bridge=${X4BR:-br0}
        nic="bridge,br=$(printf '%s' "$bridge" | sed 's/,/,,/g'),model=esp32_wifi"
        helper=$(dirname "$qemu")/qemu-bridge-helper
        # Build trees keep the helper beside QEMU; installed QEMU locates libexec itself.
        if [ -x "$helper" ]; then
          # QEMU treats a helper path containing spaces/tabs as a shell command.
          case "$helper" in
            *' '*|*'	'*) helper="'$(printf '%s' "$helper" | sed "s/'/'\\\\''/g")'" ;;
          esac
          nic="$nic,helper=$(printf '%s' "$helper" | sed 's/,/,,/g')"
        fi
        ;;
    esac
    echo "eink-qemu: Wi-Fi bridged through $bridge (LAN DHCP)" >&2
    ;;
  *) echo 'X4WIFI_MODE must be nat or bridge' >&2; exit 2 ;;
  esac
  set -- -nic "$nic" "$@"
fi
# Calibrated X3/X4/X4 Pro costs use 1 ns ticks; Picco keeps 4 ns ticks.
case "${X4TURBO:-0}" in
  0) set -- -icount shift=$icount_shift,sleep=on "$@" ;;
  1)
    # The helper emits whitespace-free arguments, one per line.
    set -- -icount shift=$icount_shift,sleep=off \
      $(sh "$here/eink-qemu/turbo-args.sh" "$machine" "$panel") "$@"
    ;;
  *) echo 'X4TURBO must be 0 or 1' >&2; exit 2 ;;
esac
if [ "$machine" = x4c ]; then
  python3 "$here/eink-qemu/touchmap.py" --x4c-panel "$img.run" "$panel"
fi
if [ "$machine" = eego_a4 ]; then
  profile=$(python3 "$here/eink-qemu/touchmap.py" "$img.run" "$@")
  machine_args=${profile%:*}
  touch_map=${profile##*:}
  [ -z "$touch_map" ] || set -- -global "gslx680.touch-map=$touch_map" "$@"
fi
if [ "$machine" = sticky ]; then : "${X4CONSOLE:=uart0}"; fi
case "${X4CONSOLE:-usb}" in
  usb) set -- -serial null -global driver=misc.esp32s3.usb_serial_jtag,property=chardev,value=cdc "$@" ;;
  uart0) set -- -serial chardev:cdc "$@" ;;
  *) echo 'X4CONSOLE must be usb or uart0' >&2; exit 2 ;;
esac
exec "$qemu" -machine "$machine_args" \
  -drive file="$img.run",if=mtd,format=raw \
  -drive file="$sd",if=sd,format=raw \
  -chardev stdio,id=cdc,mux=off \
  -monitor unix:/tmp/eink-qemu-mon.sock,server,nowait -display sdl,show-cursor=on \
  "$@"
