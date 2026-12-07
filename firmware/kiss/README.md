# OpenCoreHop KISS modem firmware

OpenCoreHop drives a LoRa board flashed as a MeshCore **KISS modem**. MeshCore does not
publish KISS modem binaries, so this folder holds what is needed to build the firmware
OpenCoreHop is tested with, and the builds we have run on real hardware.

It is MeshCore's own `examples/kiss_modem` with a small patch. MeshCore is MIT licensed
(see `MESHCORE-LICENSE.txt`); the patch is offered under the same terms.

## What the patch changes

Base: MeshCore **1.19.0** (tag `companion-v1.19.0`, commit `a2921870`, 3 December 2026),
whose KISS modem is firmware version 2: adjustable AGC reset interval, external front-end
controls, boosted RX gain. Builds 1 to 3 were made on MeshCore `dev` at `ae283810`
(22 November); MeshCore changed nothing in the KISS modem or in the radio code between
that commit and 1.19.0, so the patch applies to both as it is.

Stock MeshCore 1.19.0 still has the two defects that items 1 and 3 remove. Measured on a
Heltec V3 on 7 December 2026: the first answer comes 5.7 s after a reset (0.7 s with this
patch), and a host that polls the noise floor reads 0 dBm right after each AGC reset,
every 32 s by default (never with this patch). On a Heltec V4.3 the same day: 6.3 s after a reset
with stock 1.19.0, 1.25 s with this patch.

1. **The noise floor is never reported as 0.** The firmware resets the receiver's AGC
   at a fixed interval (30 s when this patch was first made, 32 s by default in 1.19.0)
   and clears the noise floor while it gathers 64 new samples. The 0 lasts well under a
   tenth of a second, but a host that polls on a fixed period can fall in step with the
   reset: on 24 November 2026 our node, polling every 30 s, read 0 dBm 116 times in a
   row (58 minutes). The modem now always answers with the last complete average.
2. **Noise floor diagnostics.** 20 bytes follow the 12 standard bytes of the GetStats
   reply (hosts that do not know them ignore them): AGC resets, completed averages,
   milliseconds since the last one, sample count, radio state, receiving flag, value
   being sampled, value reported.
3. **Ready in 0.8 s instead of 5.9 s.** Recent MeshCore looks for a GPS for 5 s at boot
   when none is attached, and the host gave up before the modem answered. Sensors now
   start on the first GetSensors request.
4. **A build number.** The second byte of the GetVersion reply, always 0 in stock
   MeshCore, carries the OpenCoreHop build number. The console uses it to tell which
   build a modem runs.

5. **Listening before sending, and a count of what had to wait** (build 2). Two new
   commands, `SetCad` (0x22) and `GetCad` (0x23), turn on the radio's hardware channel
   activity detection before each transmission, as `set cad on` does on a MeshCore
   repeater. It is off at power-on and off unless the console's `kiss.cad` setting asks
   for it. Their reply also carries the number of transmissions the modem has held back
   because the channel was busy since it started, CAD on or off: that figure is the reason
   to run this build. On our bench the modem's ordinary detection already saw every real
   transmission and CAD added nothing measurable, while raising a false "busy" about once
   in 250 scans on a quiet channel; treat CAD as something to measure on your own network.

6. **A look across the band** (build 3). `ScanBand` (0x24) steps the receiver across a
   range of frequencies, listens a few milliseconds on each and reports the strongest
   and the average level heard there, then returns to the channel. It is a level meter
   moved across the band, not a spectrum analyser, and the modem receives nothing on
   its own channel while it sweeps: the console asks for it on a button, with a
   confirmation. On our bench it showed two steady levels at exact multiples of 12 MHz,
   which we take for the electronics next to the radio rather than transmitters.

7. **On MeshCore 1.19.0** (build 4). The same changes, carried onto the 1.19.0 release.

## Build

```bash
git clone https://github.com/meshcore-dev/MeshCore.git
cd MeshCore
git checkout companion-v1.19.0
git apply /path/to/OpenCoreHop/firmware/kiss/opencorehop-kiss.patch
pio run -e Heltec_v3_kiss_modem      # Heltec V3
pio run -e heltec_v4_kiss_modem      # Heltec V4
```

The application image is `.pio/build/<environment>/firmware.bin`.

The image embeds the paths of the files it was compiled from. To keep your own folders
out of an image you mean to share, map them away:

```bash
export PLATFORMIO_BUILD_FLAGS="-ffile-prefix-map=$HOME/.platformio=/pio -ffile-prefix-map=$PWD=/src -fmacro-prefix-map=$HOME/.platformio=/pio -fmacro-prefix-map=$PWD=/src"
pio run -e Heltec_v3_kiss_modem -t clean && pio run -e Heltec_v3_kiss_modem
```

## Flash

The application image goes to offset `0x10000`. The partition table is the same as the
other MeshCore firmwares for the board, so a board that already runs MeshCore keeps its
identity key and settings.

```bash
esptool.py --chip esp32s3 --port /dev/ttyUSB0 --baud 460800 write_flash 0x10000 firmware.bin
```

Stop the repeater service first, and keep a full backup of the board
(`esptool.py read_flash 0 ALL backup.bin`) before the first flash. That backup holds the
modem's private key: keep it to yourself.

If esptool stops with "Corrupt data", lower `--baud`: on a Mac, a Heltec V3 that could not
be read at 460800 was read without fault at 230400. The console's KISS Modem page does
this by itself: a read or a write that fails is done again at 230400, then at 115200.

## Builds

The builds are shipped inside the program, in
[`repeater/firmware/kiss`](../../repeater/firmware/kiss): `builds.json` lists each one
with its board, build number, MeshCore base commit and SHA-256, and `builds/` holds the
images. A build is listed only after it has run on that board. The console's KISS Modem
page offers them for the modem in service, so a node with no Internet access can still
update its modem.

Two things to know about the Heltec V4:

- Its firmware decides the board's name when it starts: `Heltec V4.3 OLED` when the radio's
  front-end module is a KCT8103L, `Heltec V4 OLED` otherwise. The same image serves both, but
  a build is offered for the exact name it was tried on: for now, the V4.3.
- After a full erase of the board, the first start prepares its file system and the modem
  answers nothing for a minute or more. Wait before concluding that the flash failed.
