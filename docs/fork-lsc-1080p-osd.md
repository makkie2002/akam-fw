# LSC Indoor 1080p — OSD firmware on this fork

Personal fork of Akam (`makkie2002/akam-fw`) for the LSC Smart Indoor 1080p
(model `lsc-indoor-1080p-ak3918`, board SI D26228). This document describes
what the forked firmware adds, how it is built, and how a camera is taken
from stock firmware to this firmware and back. It is the record of the
setup currently running on the camera, not an upstream contribution.

## Branches

| Branch | Content | Status |
|---|---|---|
| `main` | OSD overlay + HA entities for it + Microphone HA switch | **Flashed on the camera** (image below); this fork's default branch, based on upstream `dev` |

Earlier experiments (OSD in four corners, a web settings GUI on port 8080,
`night.ir_led=on`, and the same OSD without the Microphone switch) were
removed from this fork; they are not part of the current firmware.

## Features

### OSD overlay (`osd.*`)

- One ISP post-processor canvas at the top-left, composited before encoding:
  date/time on line 1 and, when `osd.text` is non-empty, a custom text line
  (up to 24 chars) under it. The canvas is created at its target position;
  the driver ignores x=16, hence the 32 px margin.
- Settings (registry rows, defaults in parentheses):
  - `osd.enabled` (`0`) — overlay on/off.
  - `osd.text` (empty) — custom line; empty hides it.
  - `osd.tz` (`system`) — timezone preset: `system`, `utc`,
    `europe-brussels`, `europe-london`, `america-newyork`,
    `america-losangeles`, `asia-tokyo`, `australia-sydney`. Presets are
    POSIX TZ rules evaluated in `osd.c` (the camera has no tzdata), DST
    included. `system` is the camera's own zone (UTC unless set elsewhere).
- Persisted in `/etc/config/akam/osd` (`enabled=`, `text=`, `tz=`), written
  only on change.
- Reachable via the signed API, the loopback control port
  (`SET osd.text ...` joins multi-word values), and Home Assistant (below).

Geometry for higher-resolution models is concentrated at the top of
`platforms/anyka-ak3918/osd.c`: `OSD_FRAME_W/H` (also used for the faked VI
channel format), `OSD_SCALE`, `OSD_LINE_PITCH`, `OSD_W/H`, `OSD_X/Y`.
The position stays top-left; there is no corner logic to port.

### Home Assistant (MQTT)

Pre-existing upstream entities are unchanged. Added on this fork:

| Entity | Type | Key | Notes |
|---|---|---|---|
| OSD timestamp | switch | `osd.enabled` | |
| OSD custom text | text | `osd.text` | |
| OSD timezone | select | `osd.tz` | same preset list as above |
| Microphone | switch | `audio.mic_enable` | on this branch only; capture opens at start, so it takes effect at the next restart |

The OSD entities are `F_OPT`: published only when the camera answers the
rows, so models without `osd.*` (the 2K) get none of them. The shared MQTT
command allow-list gained the `text` component. See `docs/mqtt.md`.

Saved (flash-writing) MQTT commands are rate-limited upstream: burst of 4,
then one per 30 seconds (`MQTT_HA_PERSIST_BURST` in `src/net/mqtt/mqtt_ha.h`);
an excess command is refused and HA shows the real value again.

### Build notes specific to the OSD

- The hardware path links Anyka SDK static libraries that are **not** in
  this repo: `AKAM_OSD_SDK_DIR=<sdk platform/lib>` at build time (see
  `platforms/anyka-ak3918/Makefile`). Without it, `osd.c` compiles to
  settings storage only and the overlay stays inert.
- `libplat_vi.a` is linked through an objcopy-renamed copy: `osd.c` provides
  `ak_vi_get_chn_attr()` because the SDK registry has no entry for akamd's
  V4L2-driven VI channels. akamd's ISP fd variable is therefore named
  `g_isp_fd_main` (the SDK array owns `g_isp_fd[]`).
- The SDK ion allocator's dma-buf `mmap()` fails through stock musl `mmap()`
  on this kernel; `osd.c` forwards `mmap` to the raw `mmap2` syscall, which
  pool activation requires.

## Building

Prerequisites (Linux/WSL): the pinned toolchain via
`tools/build/bootstrap.sh`, `gdb-multiarch` (time64 gate), squashfs-tools,
tar/xz, plus the Anyka SDK library directory for the OSD path.

```bash
tools/build/bootstrap.sh   # once, fetches pinned tools (incl. dropbear)
AKAM_OSD_SDK_DIR=/path/to/sdk/lib AKAM_KIT_ALLOW_DIRTY=1 \
  bash tools/release/make_kit.sh --model lsc-indoor-1080p-ak3918 --out dist/kit
```

`AKAM_KIT_ALLOW_DIRTY=1` marks the kit `kit_grade=test` (used for personal
builds from a branch); assembly then needs `--allow-test-kit`.

## From stock firmware to this firmware

### 0. Back up the stock firmware first (do not skip)

Dump all eight partitions (`mtdblock0`…`mtdblock7`) from a root shell
(stock has no SSH; use the SD toolkit's root environment), e.g.:

```sh
for i in 0 1 2 3 4 5 6 7; do cat /dev/mtdblock$i > /sd/backup/mtdblock$i.bin; done
md5sum /sd/backup/*.bin > md5sums.txt
```

Verify the md5sums, keep **two copies off the camera**, and never edit the
backup in place. Partition map (`/proc/mtd`): UBOOT, ENV, ENVBK, DTB,
KERNEL, ROOTFS, CONFIG, APP (`mtd7`, 5 MiB, the only partition written by
every procedure below).

The first-boot SD card for a precompiled image (steps 1–2 combined) can be
prepared with `tools/flash_stock.py` (stdlib-only Python): it downloads and
pin-verifies the toolkit, applies the first-boot configuration, and adds
the image, `flash_tool`, the flash scripts and your stock `mtdblock7.bin`.
Insert the card, power on, and let the camera flash itself; see the
script's `--help` for the exact arguments.

### 1. First conversion: stock → Akam (SD toolkit autoflash)

The SD toolkit (`leo_autoflash`) boots its own environment from the card,
stops the vendor app, assembles the Akam APP image on the camera, flashes
the APP partition with per-chunk read-back verification, and reboots. This
is how this camera received Akam originally; cardless boot was verified
afterwards (SSH dropbear on the Akam image). Stock has no SSH, so this
first step cannot be done over the network.

### 2. Assemble this firmware's image (on a PC)

```bash
bash firmware/lsc-indoor-1080p-ak3918/image/assemble_from_kit.sh \
  --backup-dir /path/to/stock-backup \
  --kit akam-kit-lsc-indoor-1080p-ak3918-<version>.tar.xz \
  --out /path/to/out --allow-test-kit
```

This unpacks your stock APP (`mtdblock7.bin`), overlays the kit, repacks
with the stock compression, checks the hardware identity against the dump,
and pads the result to the 5 MiB APP partition. Check the summary:
`hardware: validated`, free bytes > 0, and record the sha256.

The resulting `.squashfs` contains proprietary stock files: keep it
**private** (never commit or publish it). The kit tarball contains only
Akam's own files and may be shared.

### 3. Update over SSH (Akam → newer Akam; the method used here)

Requires a camera already running Akam with root SSH. The currently flashed
image was installed exactly this way:

1. Copy the image and the kit's `flash_tool` to the camera's `/tmp`
   (tmpfs, 22 MiB — check free space first) and verify both md5sums
   on the camera.
2. Optional probe: run `flash_tool` on an oversize dummy file; it must
   refuse on size **before** erasing anything.
3. Flash while the system keeps running (do **not** stop akamd or its
   supervisor `akam_run.sh`: the stock watchdog process reboots the SoC
   within ~30 s if akamd is down — learned the hard way):

   ```sh
   /tmp/flash_tool /tmp/fw.squashfs /dev/mtd7
   ```

   `flash_tool` erases, writes and read-back-verifies per erase block
   with retries. Run it detached with a log file so an SSH drop cannot
   kill it mid-write; never reboot on a failed flash — retry, or recover
   via step 4.
4. Verify the partition: `md5sum /dev/mtd7` must equal the image md5.
5. `reboot`, then check: clean boot, no bind mounts needed
   (`grep -c ' /usr/bin/akamd ' /proc/mounts` is 0), `GET osd.enabled`,
   stream with overlay, audio track present if `audio.mic_enable=1`,
   HA entities discovered.

Power loss mid-flash corrupts the APP partition (camera then needs the SD
toolkit recovery in step 4). Keep mains power stable and do not interrupt
the write.

### 4. Rollback

- APP-only rollback: flash the stock `mtdblock7.bin` (or the previously
  flashed Akam squashfs) with the same `flash_tool` procedure.
- Full stock restore: SD toolkit with the complete 8-partition backup.
- Settings in `/etc/config/akam/` survive reflashing and are ignored by
  firmware that does not know them (e.g. stock ignores the `osd` file).

## RAM-only trials (development)

Before flashing, builds were tested without touching flash: copy the binary
to `/tmp`, `mount --bind` it over `/usr/bin/akamd`, restart akamd. A reboot
returns to the flashed firmware unconditionally. Warnings from practice:

- Do not freeze/stop `akam_run.sh` or leave akamd down: the watchdog
  reboots the camera (~30 s).
- `/tmp` is 22 MiB tmpfs; stacked trial binaries fill it (a truncated
  upload once resulted — always md5-verify on the camera **before**
  mounting, and mount only after verification).
- Stacked bind mounts cannot be removed file-by-file (`Device or resource
  busy`); a reboot clears them all at once.

## Currently flashed image (this camera)

- Source: branch `main` (based on upstream `dev` at `9d0290d`),
  OSD commits `b2e3752`/`d9644a1`/`0765959`, Microphone switch `024c2e2`
  (OSD overlay + HA entities + Microphone switch, on `feat/osd-timestamp`).
- Image: `ak_rtsp_firmware_20261222_231414.squashfs`,
  sha256 `ec3e12aa1c65c126ecc83f19ef01576fca96987dc9e55a8f26599f19a4803435`,
  md5 `4369e8a8cadfead10f5205fa5ddd9df2`, padded to 5242880 bytes.
  Kit `akam-kit-lsc-indoor-1080p-ak3918-0.2.0-dev` (grade=test, personal build).
- Kept locally with the stock backup; not in git (contains stock files).
