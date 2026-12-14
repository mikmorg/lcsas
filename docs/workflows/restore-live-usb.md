# Live-USB Restore (No Working Operating System)

> **Single source for the steps:** the heir's step-by-step procedure is `recovery/docs/RESTORE.txt` (Linux and macOS) and `recovery/docs/RESTORE_WINDOWS.txt` (Windows) on the META disc. In the repository: [RESTORE.txt](../../recovery/docs/RESTORE.txt), [RESTORE_WINDOWS.txt](../../recovery/docs/RESTORE_WINDOWS.txt). This file covers the no-OS journey and the tests that validate it. The steps themselves are in BOOT.txt and RESTORE.txt.

> The *no-OS* restore journey: the heir (or the owner) has the LCSAS
> discs but no computer with a working operating system. **LCSAS discs
> are NOT bootable** — the route is any other working computer, or a
> current live-Linux USB stick booted on the dead machine. This is the
> on-disc `recovery/docs/BOOT.txt` procedure in repo-docs form (owned by
> plan BOOT-01; the live-USB path itself is validated under BOOT-04).

Historical note: earlier docs routed this scenario to "boot the META
disc directly". No disc any build ever produced was bootable — the boot
scaffolding was never built. It was dropped in 2026-06 and deleted in
2026-11 (#688). The repository tag `archive/pre-1.0-history` still holds it;
`experimental/boot/README.md` at that tag has the decision record and
the revival precondition (BOOT-08).

Sibling docs for gentler scenarios:

- `docs/workflows/restore-host-linux.md` — working Linux host
- `docs/workflows/restore-windows.md` — working Windows host
- `docs/workflows/restore-disc-only.md` — single-disc spot restore
- `docs/workflows/recovery-toolchain.md` — binary cascade architecture

---

## Option 1 — Use any other computer

Any working computer with an optical drive (internal or USB) can run
the restore: a friend's machine, a library computer, a second-hand
laptop. Insert the newest META disc (if its tools fail, the one burned
closest in date to your data discs), open `START_HERE.txt`, and follow the
section for that machine's operating system (Windows → `restore.bat` /
`RESTORE_WINDOWS.txt`; macOS or Linux → `restore.sh` / `RESTORE.txt`).

## Option 2 — Boot a live-Linux USB stick on the dead machine

**Prerequisites:** any other working computer for a few minutes (to
prepare the stick), a USB stick of 8 GB or more, and an optical drive
on the dead machine (internal or USB).

1. On any working machine, download a current mainstream Linux live
   desktop image. **Ubuntu Desktop LTS** is the concrete example; any
   current major Linux distribution works.
2. Write the image to the USB stick using the distribution's official
   instructions (search: *create Ubuntu live USB* — the official tools
   run on Windows, macOS, and Linux).
3. Boot the dead machine from the stick: press the boot-menu key at
   power-on (commonly F12, F2, Esc, or Del) and pick the USB stick.
4. Choose **"Try Ubuntu"** (run without installing). You now have a
   full Linux desktop running from RAM.
5. Insert the newest LCSAS META disc. Most live systems auto-mount it when you
   click the disc in the file manager; otherwise:

   ```sh
   sudo mkdir -p /mnt
   sudo mount -o ro /dev/sr0 /mnt
   ```

6. Plug in a USB disk with room for the restored files (the live
   system's own folders are in RAM) and run the restore into a folder
   on it. The desktop mounts it under `/media/ubuntu/`, named as the
   disk is named; here it is `USB-DISK`:

   ```sh
   sh /mnt/recovery/scripts/restore.sh --restore-folder /media/ubuntu/USB-DISK/restored
   ```

   The script copies its tools to `~/lcsas-tools` so the
   META disc can come out, then asks for your newest data disc (the
   latest year in its label, then the highest number), the backup set
   and its password, and walks through the data disc swaps.
   `recovery/docs/RESTORE.txt` on the disc is the full manual from
   this point. On a live system the home folder is in RAM, so the
   tools folder, and the copies of the discs in it, are lost at
   power-off: a restore that stops can be carried on only until then
   (`sh ~/lcsas-tools/resume.sh`). To keep the copies of the
   discs, put the pack cache on a real disk, e.g.
   `LCSAS_PACK_CACHE_DIR=/media/ubuntu/USBDISK/lcsas-pack-cache`; after
   a power-off, run `restore.sh` from the META disc again with the same
   setting and the discs in that cache are not asked for again. The
   pack cache needs no programs to run from it, so any USB disk works.
   The tools folder (`LCSAS_TOOLS_DIR`) does: a FAT32 stick, as the
   desktop mounts it, cannot run programs, and `restore.sh` then falls
   back to a temporary folder in RAM. Put the tools folder only on a
   disk formatted for Linux, such as ext4.
7. **A folder in RAM is lost at power-off** — a live system's home
   directory (`/home/ubuntu`) lives in RAM. `restore.sh` detects a
   RAM-backed target (a tmpfs, or the overlay a live session's root
   is: Ubuntu's, Debian's, Fedora's) and asks for confirmation before
   the password, or again for the folder when it asked for one. Files
   restored there must be copied to a real disk before powering off
   (and must fit in RAM).

## Why this works decades out

A current live image is maintained by an OS vendor *today*: it is
Secure-Boot signed (modern firmware accepts it without configuration
changes) and carries current hardware drivers (it boots on machines
that did not exist when the discs were burned). The LCSAS recovery
binaries are static and need nothing from the host beyond a kernel —
the live system only has to boot and mount the disc. Always download a
**current** image rather than archiving one next to the discs: an old
image rots against new hardware; a current one never does. (Validation
of this replacement path is BOOT-04's deliverable.)

## Source refs

- On-disc procedure: `recovery/docs/BOOT.txt` (same steps, plain text)
- Decision-flow routing: `recovery/docs/RESTORE.txt` ("Do you have a
  working OS?")
- Routing guard test:
  `tests/recovery_hardening/test_no_boot_deadend_routing.py`
- Docs-vs-CLI contract gate:
  `tests/recovery_hardening/test_boot_docs_reality.py`
- Dropped boot scaffolding: `experimental/boot/README.md` at the
  repository tag `archive/pre-1.0-history`
- Boot tripwire test:
  `tests/recovery_hardening/test_boot_path_quarantined.py`
