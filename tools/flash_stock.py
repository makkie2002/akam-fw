#!/usr/bin/env python3
"""Prepare a first-boot microSD card that flashes a precompiled Akam APP
image onto a stock LSC Indoor 1080p camera.

    python flash_stock.py --image ak_rtsp_firmware_YYYYMMDD_HHMMSS.squashfs \
        --kit akam-kit-lsc-indoor-1080p-ak3918-<version>.tar.xz \
        --mtd7 mtdblock7.bin --pubkey ~/.ssh/akam.pub \
        --ssid YOURWIFI --pass YOURPASSWORD --sd-drive E:\\

The card gets the pinned lsc-tuya-toolkit payload (downloaded from GitHub
and tree-hash verified, or read from --toolkit-dir), configured for
telnet+offline+your Wi-Fi, plus the flash files at its root:
custom_firmware/<image>, flash_tool, the install scripts and your stock
APP backup as original_firmware/mtdblock7.bin (for restore.sh).

Then: put the card in the camera, power it on, and wait. The camera
flashes the APP partition itself (per-chunk verified) and reboots into
Akam. Do not power it off during those minutes. Leave the card in for
the first Akam boot, validate SSH with your key, then remove the card
and reboot (no telnet afterwards).

Python 3.8+, standard library only. The image must come from your own
camera's stock dump (assemble_from_kit.sh); it contains proprietary
stock files -- keep it private, never publish it.
"""

import argparse
import hashlib
import io
import re
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

PIN_COMMIT = "396db8a835d9787b2997de038b48f645c837e754"
PIN_TREE_SHA = "3aa3f698fd6d6f228ee785726970f708035799aa5bbcb73ef369bc3757747c2f"
TOOLKIT_URL = f"https://github.com/tasarren/lsc-tuya-toolkit/archive/{PIN_COMMIT}.tar.gz"
MTD7_SIZE = 5242880
MAX_TOOLKIT_BYTES = 64 << 20
IMAGE_RE = re.compile(r"^ak_rtsp_firmware_[0-9]{8}_[0-9]{6}\.squashfs$")
FLASH_SCRIPTS = ["install_with_flash_tool.sh", "flash_guard.sh",
                 "preflight_check.sh", "restore.sh", "akam_hwcheck.sh"]


def die(msg):
    print(f"flash_stock: error: {msg}", file=sys.stderr)
    raise SystemExit(2)


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def tree_hash(files):
    """Same recipe as tools/sd/sd_card.sh: sha256 over '<hash>  ./<path>' lines."""
    h = hashlib.sha256()
    for name in sorted("./" + p for p in files):
        h.update(f"{sha256_hex(files[name[2:]])}  {name}\n".encode())
    return h.hexdigest()


def read_tree(root):
    """Every plain file under root, as {slash-path: bytes}. Links etc. refused."""
    root = Path(root)
    out = {}
    stack = [("", root)]
    while stack:
        rel, dirp = stack.pop()
        if not dirp.is_dir():
            die(f"toolkit: {dirp} is not a directory")
        for entry in sorted(dirp.iterdir(), key=lambda e: e.name):
            p = f"{rel}{entry.name}" if not rel else f"{rel}/{entry.name}"
            if entry.is_symlink():
                die(f"toolkit: {p} is not a plain file")
            if entry.is_dir():
                stack.append((p, entry))
            elif entry.is_file():
                out[p] = entry.read_bytes()
            else:
                die(f"toolkit: {p} is not a plain file")
    return out


def load_toolkit_local(dirpath):
    files = read_tree(Path(dirpath) / "sd_card")
    got = tree_hash(files)
    if got != PIN_TREE_SHA:
        die(f"sd_card tree hash mismatch (got {got}): refusing")
    return files


def download_toolkit(url):
    print(f"downloading pinned toolkit ({PIN_COMMIT[:12]}) ...")
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read(MAX_TOOLKIT_BYTES + 1)
    except Exception as e:  # network, HTTP, timeout
        die(f"toolkit download failed: {e}")
    if len(data) > MAX_TOOLKIT_BYTES:
        die("toolkit archive is larger than allowed (64 MiB)")
    files, total = {}, 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for m in tf.getmembers():
            parts = m.name.split("/", 1)
            if len(parts) < 2 or not (parts[1] == "sd_card" or parts[1].startswith("sd_card/")):
                continue
            rel = parts[1][len("sd_card/"):] if parts[1].startswith("sd_card/") else ""
            if m.isdir():
                continue
            if not m.isfile() or rel.startswith("/") or ".." in rel.split("/"):
                die(f"toolkit: unsafe or non-file entry {m.name!r}")
            total += m.size
            if total > MAX_TOOLKIT_BYTES:
                die("toolkit archive is larger than allowed (64 MiB)")
            files[rel] = tf.extractfile(m).read()
    if tree_hash(files) != PIN_TREE_SHA:
        die("sd_card tree hash mismatch after download: refusing")
    return files


def kit_file(tf, suffix):
    for m in tf.getmembers():
        if m.isfile() and m.name.endswith(suffix):
            return tf.extractfile(m).read()
    die(f"kit: {suffix} not found in the kit archive")


def shq(s):
    return "'" + s.replace("'", "'\\''") + "'"


def check_pubkey(path):
    if not Path(path).is_file():
        die(f"public key file not found: {path}")
    raw = Path(path).read_bytes()
    if b"PRIVATE KEY" in raw:
        die("the key file holds a PRIVATE key: never put it on the card")
    lines = raw.decode("utf-8", "replace").rstrip("\r\n").split("\n")
    lines = [l.rstrip("\r") for l in lines]
    fields = lines[0].split() if len(lines) == 1 else []
    if len(lines) != 1 or len(fields) < 2 or fields[0] != "ssh-ed25519":
        die("the public key file must hold exactly one ssh-ed25519 line")
    blob = fields[1]
    if not re.fullmatch(r"[A-Za-z0-9+/]+", blob) or not blob.startswith("AAAAC3NzaC1lZDI1NTE5") or len(blob) != 68:
        die("the key blob does not look like an ed25519 public key")
    return raw.replace(b"\r\n", b"\n")  # LF only, as the camera reads it


def build_payload(toolkit, image_name, image, flash_tool, scripts, mtd7, pubkey_lf, ssid, pw):
    files = dict(toolkit)
    files.pop("custom/state/shadow.done", None)
    files["custom/state/dump.done"] = b""

    def need(name):
        if name not in files:
            die(f"toolkit: {name} missing in the sd_card tree")
        return files[name].decode("utf-8", "surrogateescape")

    conf = need("custom/configs/hack.conf")
    conf = re.sub(r"(?m)^TELNET=.*$", "TELNET=1", conf)
    conf = re.sub(r"(?m)^TELNET_PORT=.*$", "TELNET_PORT=24", conf)
    conf = re.sub(r"(?m)^OFFLINE=.*$", "OFFLINE=1", conf)
    if len(re.findall(r"(?m)^(TELNET=1|TELNET_PORT=24|OFFLINE=1)$", conf)) != 3:
        die("hack.conf edits did not apply")
    files["custom/configs/hack.conf"] = conf.encode("utf-8", "surrogateescape")
    files["custom/configs/wifi.conf"] = (
        f"MODE=sta\nSSID={shq(ssid)}\nPASS={shq(pw)}\nSECURITY=3\nDHCP=1\n").encode()

    ep = need("custom/scripts/entrypoint.sh")
    lines = ep.splitlines(keepends=True)
    lock = "# DECLOUD_ENTRYPOINT_LOCK\nmkdir /tmp/decloud_entrypoint.lock 2>/dev/null || exit 0\n"
    if len(lines) >= 2:
        lines.insert(1, lock)
    else:
        lines.append(lock)
    files["custom/scripts/entrypoint.sh"] = "".join(lines).encode("utf-8", "surrogateescape")

    hs = need("hack.sh")
    if hs and not hs.endswith("\n"):
        hs += "\n"
    files["hack.sh"] = (hs + '# DECLOUD_WIZARD_HOOK\n'
                        '/bin/sh "${SCRIPTS_DIR}/entrypoint.sh" >/dev/null 2>&1 &\n'
                        ).encode("utf-8", "surrogateescape")

    files["AKAM_MAINTENANCE"] = b""
    files["akam/authorized_keys"] = pubkey_lf
    files[f"custom_firmware/{image_name}"] = image
    files["flash_tool"] = flash_tool
    for name in FLASH_SCRIPTS:
        files[name] = scripts[name]
    files["original_firmware/mtdblock7.bin"] = mtd7

    for p in files:
        if "/" not in p and p.lower().endswith(".bin"):
            die(f"a *.bin sits at the card root ({p}): refusing "
                "(stock tf_update.sh would run system_upgrade on it)")
    return files


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", required=True, help="precompiled ak_rtsp_firmware_YYYYMMDD_HHMMSS.squashfs")
    ap.add_argument("--kit", required=True, help="akam-kit-<model>-<version>.tar.xz (for flash_tool + scripts)")
    ap.add_argument("--mtd7", required=True, help="stock APP backup mtdblock7.bin (5242880 bytes, for restore)")
    ap.add_argument("--pubkey", required=True, help="your ssh-ed25519 PUBLIC key file")
    ap.add_argument("--ssid", required=True, help="Wi-Fi SSID for the camera's first boot")
    ap.add_argument("--pass", required=True, dest="password", help="Wi-Fi password (ends up on the card in clear text)")
    ap.add_argument("--sd-drive", help="mounted SD card root, e.g. E:\\ (Windows) or /media/you/SDCARD (Linux)")
    ap.add_argument("--out", help="staging directory to build the card tree in (instead of --sd-drive)")
    ap.add_argument("--toolkit-dir", help="local lsc-tuya-toolkit clone (its sd_card/ is used; pin-checked)")
    ap.add_argument("--toolkit-url", default=TOOLKIT_URL, help="toolkit tarball URL (default: pinned commit)")
    ap.add_argument("--force", action="store_true", help="allow a non-empty --out staging directory")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    args = ap.parse_args(argv)
    if bool(args.sd_drive) == bool(args.out):
        die("give exactly one of --sd-drive or --out")
    if "\n" in args.ssid or "\n" in args.password or "\r" in args.ssid + args.password:
        die("SSID/password must not contain newlines")

    image_path = Path(args.image)
    if not image_path.is_file():
        die(f"image not found: {image_path}")
    if not IMAGE_RE.match(image_path.name):
        die(f"image name must look like ak_rtsp_firmware_YYYYMMDD_HHMMSS.squashfs (got {image_path.name})")
    image = image_path.read_bytes()
    if not image or len(image) > MTD7_SIZE:
        die(f"image must be 1..{MTD7_SIZE} bytes, is {len(image)}")
    print(f"image: {image_path.name} ({len(image)} bytes) sha256 {sha256_hex(image)}")

    mtd7 = Path(args.mtd7).read_bytes() if Path(args.mtd7).is_file() else die(f"mtd7 backup not found: {args.mtd7}")
    if len(mtd7) != MTD7_SIZE:
        die(f"the stock APP backup is not {MTD7_SIZE} bytes (is {len(mtd7)})")

    pubkey_lf = check_pubkey(args.pubkey)

    toolkit = load_toolkit_local(args.toolkit_dir) if args.toolkit_dir else download_toolkit(args.toolkit_url)
    print(f"toolkit: sd_card tree {tree_hash(toolkit)[:12]}... verified, {len(toolkit)} files")

    try:
        kf = tarfile.open(args.kit, "r:xz")
    except Exception as e:
        die(f"cannot open kit {args.kit}: {e}")
    with kf:
        flash_tool = kit_file(kf, "/bin/flash_tool")
        scripts = {}
        for name in FLASH_SCRIPTS:
            suffix = ("/scripts/hwcheck/" if name == "akam_hwcheck.sh" else "/scripts/flash/") + name
            scripts[name] = kit_file(kf, suffix)
    if not flash_tool:
        die("kit flash_tool is empty")

    files = build_payload(toolkit, image_path.name, image, flash_tool, scripts,
                          mtd7, pubkey_lf, args.ssid, args.password)
    total = sum(len(b) for b in files.values())
    dirs = ["logs", "custom/state"]

    dest = Path(args.sd_drive or args.out)
    if args.sd_drive:
        if not dest.is_dir():
            die(f"SD drive not found (mount the card first): {dest}")
        if sys.platform == "win32" and dest.resolve() == Path(dest.anchor).resolve() \
                and dest.anchor.upper() == Path(sys.executable).anchor.upper():
            die("refusing to write to the system drive root")
        free = shutil.disk_usage(dest).free
        if free < total:
            die(f"SD card has {free} bytes free, the payload needs {total}")
    else:
        if dest.exists() and any(dest.iterdir()) and not args.force:
            die(f"{dest} is not empty (use --force to write into it anyway)")

    print(f"\nwriting {len(files)} files ({total / 1e6:.1f} MB) to {dest}")
    if not args.yes and input("type YES to continue: ").strip() != "YES":
        die("aborted by user")
    for rel, data in sorted(files.items()):
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    for d in dirs:
        (dest / d).mkdir(parents=True, exist_ok=True)
    print(f"done. {len(files)} files on {dest}.")

    print("""
Next steps:
  1. Eject the card properly and put it in the camera.
  2. Power the camera on and wait. It flashes the APP partition itself
     (a few minutes) and reboots into Akam -- do not power it off.
  3. Leave the card in for the first Akam boot, check SSH with your key
     and the stream in your player, then remove the card and reboot
     (no telnet afterwards).
""")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
