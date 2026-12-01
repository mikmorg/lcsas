#!/usr/bin/env bash
# teardown.sh — remove everything setup.py installed. Idempotent.

set -uo pipefail

if [[ $EUID -ne 0 ]]; then
    exec sudo "$0" "$@"
fi

# End a blind run cut short that still holds the run lock (#1030).  The
# lock is fd 9 of run.sh, open on this directory (run.sh, #559); a run
# whose driver was killed (a sweep's outer timeout cannot signal the
# root-owned run.sh) kept it, and the next run failed "another
# blind-restore run is already in progress".  The holders are found by
# that open directory fd, not by name; /proc/locks names the flock(1)
# process that took the lock, which has already exited.  Each gets TERM
# (run.sh then ends its agent), then KILL after 30 s.
HARNESS="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
lock_holders() {
    local p fd
    for p in /proc/[0-9]*; do
        for fd in "$p"/fd/*; do
            if [[ "$(readlink "$fd" 2>/dev/null)" == "$HARNESS" ]]; then
                echo "${p#/proc/}"
                break
            fi
        done
    done
}
if ! flock -n "$HARNESS" true 2>/dev/null; then
    holders="$(lock_holders | grep -vx "$$" || true)"
    if [[ -n "$holders" ]]; then
        echo "teardown: ending a blind run that still holds the run lock (pid $(echo $holders))"
        # shellcheck disable=SC2086  # one pid per word
        kill -TERM $holders 2>/dev/null || true
        for _ in $(seq 30); do
            flock -n "$HARNESS" true 2>/dev/null && break
            sleep 1
        done
        if ! flock -n "$HARNESS" true 2>/dev/null; then
            holders="$(lock_holders | grep -vx "$$" || true)"
            # shellcheck disable=SC2086
            [[ -n "$holders" ]] && kill -KILL $holders 2>/dev/null || true
        fi
    fi
fi

# Unmount whatever the blind run mounted from the cdemu virtual drive
# BEFORE unloading it -- a drive can't cleanly unload while its disc is
# still mounted, and a left-behind mount is exactly what broke #440: wine
# maps `d: -> /media` in every fresh WINEPREFIX when something is really
# mounted there, so a stale /media mount makes restore.bat's D:-Z: scan
# (tests/recovery_hardening/test_restore_bat_wine_smoke.py) find a phantom
# backup set instead of reporting "could not find an LCSAS backup set".
# Only unmount mountpoints actually backed by the cdemu drive (/dev/sr0),
# never anything else that might happen to be mounted at /media.
for mp in $(findmnt -rno TARGET -S /dev/sr0 2>/dev/null || true); do
    umount "$mp" >/dev/null 2>&1 || true
done

bash "$(cd "$(dirname "$0")/../../.." && pwd)/scripts/cdemu_drive.sh" unload >/dev/null 2>&1 || true

# Stop the agent before unmounting its home: a process whose cwd is in ~
# keeps the bind mount busy.
if id lcsas-blind >/dev/null 2>&1; then
    pkill -u lcsas-blind 2>/dev/null || true
    sleep 1
    pkill -9 -u lcsas-blind 2>/dev/null || true
fi
# setup.py bind-mounts the agent home from /scratch/lcsas-blind-store.
# Unmount it before the user and its home are deleted below; otherwise
# that would empty the /scratch copy and fail to remove the mountpoint.
if mountpoint -q /home/lcsas-blind; then
    umount /home/lcsas-blind 2>/dev/null || umount -l /home/lcsas-blind
fi

rm -rf /var/lib/disc-vault          # a symlink into the store (older: a dir)
rm -rf /opt/disc-robot
rm -rf /var/lib/lcsas-blind-test    # a symlink into the store (older: a dir)
rm -rf /scratch/lcsas-blind-store   # fixture, vault and agent home data
rm -rf /scratch/lcsas-blind-claude-cfg  # agent CLAUDE_CONFIG_DIR (off "/")
rm -rf /home/lcsas-blind/.claude-cfg     # legacy on-"/" location, pre-fix
rm -rf /mnt/lcsas-data/blind-test  # legacy v1 location, harmless if absent
rm -f  /usr/local/bin/disc-loader
rm -f  /usr/local/libexec/cdemu_drive.sh
rm -f  /var/log/disc-loader.log
rm -f  /etc/sudoers.d/lcsas-blind
rm -f  /etc/sysctl.d/99-blind-restore.conf

# Drop the ACL entry setup.py used to hide leftover directories from the
# agent (setup.py LEAK_DIRS), while the user name still resolves.  Owner
# and mode were never changed.  Also drop the mask entry setfacl added,
# unless the directory has ACL entries of its own, so it ends up exactly
# as it was.
for d in /mnt/staging /scratch/cargo-target; do
    [[ -d "$d" ]] || continue
    setfacl -x u:lcsas-blind "$d" 2>/dev/null || true
    getfacl -cp "$d" 2>/dev/null | grep -qE '^(user|group):[^:]+:' \
        || setfacl -x m:: "$d" 2>/dev/null || true
done

if id lcsas-blind >/dev/null 2>&1; then
    pkill -u lcsas-blind || true
    userdel -r lcsas-blind 2>/dev/null || userdel lcsas-blind 2>/dev/null || true
fi

sysctl -w kernel.dmesg_restrict=0 >/dev/null 2>&1 || true

# Restore hidden vhba udev rule if setup.py renamed it.
if [[ -f /etc/udev/rules.d/.60-vhba.rules.bak ]]; then
    mv /etc/udev/rules.d/.60-vhba.rules.bak /etc/udev/rules.d/60-vhba.rules
fi

# Restore renamed directories and unlock sealed ones.
[[ -d /mnt/.optical-test ]] && mv /mnt/.optical-test /mnt/cdemu-test 2>/dev/null || true
[[ -d /scratch/.optical-test ]] && mv /scratch/.optical-test /scratch/cdemu-test 2>/dev/null || true
for d in /mnt/cdemu-test /scratch/cdemu-test; do
    [[ -d "$d" ]] && chmod 755 "$d" 2>/dev/null || true
done

echo "teardown complete"
