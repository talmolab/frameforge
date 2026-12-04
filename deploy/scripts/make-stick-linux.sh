#!/usr/bin/env bash
# make-stick-linux.sh — build the frameforge install stick on Linux.
#
#   sudo bash deploy/scripts/make-stick-linux.sh <ubuntu-server.iso> </dev/sdX | /dev/disk/by-id/usb-...> [autoinstall-dir]
#
# Linux version of make-stick.sh (macOS). Same stick, same steps:
#   1. dd the stock ISO onto the whole stick
#   2. sgdisk -e (GPT backup to the end of the stick), then
#      sgdisk -n 0:0:+64M -t 0:0700 -c 0:CIDATA (first free number, 64 MiB, basic data)
#   3. have the kernel re-read the table (macOS needs an unplug/replug here; Linux doesn't)
#   4. FAT16 labelled CIDATA (mkfs.fat -F 16 -n = newfs_msdos -F 16 -v), copy
#      user-data and meta-data
#   5. read the files and the ISO partitions back from the stick
# Everything on the stick is erased. autoinstall-dir defaults to this checkout's
# deploy/autoinstall. Needs sgdisk (gdisk) and mkfs.fat (dosfstools).
#
# Refuses unless the device is a whole disk, removable, on USB, and nothing on it is
# mounted, used as swap or held by another device. Unmount auto-mounted volumes first:
#   udisksctl unmount -b /dev/sdX1     (and each other mounted partition)
#
# While it works it holds a BSD lock on the stick (systemd.io/BLOCK_DEVICE_LOCKING), so
# udev doesn't probe it and the desktop doesn't auto-mount new partitions between steps.

set -euo pipefail
export LC_ALL=C

usage="usage: make-stick-linux.sh <ubuntu-server.iso> </dev/sdX> [autoinstall-dir]"
ISO="${1:?$usage}"
DEV_ARG="${2:?$usage}"
AUTOINSTALL="${3:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../autoinstall" && pwd)}"
LABEL=CIDATA

die() { echo "error: $*" >&2; exit 1; }
trim() { sed 's/^[[:space:]]*//; s/[[:space:]]*$//'; }

[ "$(uname -s)" = Linux ] || die "this script targets Linux"
[ "$(id -u)" -eq 0 ] || die "run with sudo"
[ -f "$ISO" ] || die "ISO not found: $ISO"
for f in user-data meta-data; do
    [ -f "$AUTOINSTALL/$f" ] || die "missing $AUTOINSTALL/$f"
done
for t in lsblk findmnt swapon blkid sgdisk blockdev wipefs mkfs.fat mountpoint flock udevadm cmp sha256sum; do
    command -v "$t" >/dev/null || die "$t not found"
done

# ----- the stick: whole disk, removable, USB -----
[ -b "$DEV_ARG" ] || die "not a block device: $DEV_ARG"
DEV="$(readlink -f -- "$DEV_ARG")"
NAME="${DEV##*/}"
[ -d "/sys/block/$NAME" ] || die "$DEV is a partition; pass the whole disk"
[ "$(lsblk -dno TYPE "$DEV" | trim)" = disk ] || die "$DEV is not a disk"
[ "$(cat "/sys/block/$NAME/removable")" = 1 ] || die "$DEV is not removable; refusing"
[ "$(lsblk -dno TRAN "$DEV" | trim)" = usb ] || die "$DEV is not on USB; refusing"
[ "$(blockdev --getss "$DEV")" = 512 ] || die "$DEV doesn't use 512-byte sectors; the ISO's GPT needs them"

# Prints one line per thing on the stick that is in use; prints nothing if it's free.
in_use() {
    local n h
    while read -r n; do
        if findmnt -rn --source "$n" >/dev/null; then echo "$n is mounted"; fi
        if swapon --show=NAME --noheadings --raw | grep -xF -- "$n" >/dev/null; then echo "$n is swap"; fi
    done < <(lsblk -lnpo NAME "$DEV")
    for h in /sys/block/"$NAME"/holders/* /sys/block/"$NAME"/"$NAME"*/holders/*; do
        if [ -e "$h" ]; then echo "${h%/holders/*} is held by ${h##*/}"; fi
    done
    return 0
}
busy="$(in_use)"
[ -z "$busy" ] || die "$(printf '%s\n' "in use, refusing:" "$busy" "Unmount first: udisksctl unmount -b <partition>")"

ISO_BYTES="$(stat -c %s "$ISO")"
DEV_BYTES="$(blockdev --getsize64 "$DEV")"
(( ISO_BYTES % 512 == 0 )) || die "ISO size is not a multiple of 512 bytes; is it an ISO?"
(( DEV_BYTES > ISO_BYTES + 80 * 1024 * 1024 )) || die "$DEV is too small for the ISO plus a 64 MiB $LABEL partition"

# If SHA256SUMS sits next to the ISO and lists it, check it.
ISO_DIR="$(cd "$(dirname -- "$ISO")" && pwd)"
ISO_BASE="$(basename -- "$ISO")"
if [ -f "$ISO_DIR/SHA256SUMS" ]; then
    want="$(awk -v f="$ISO_BASE" '$2 == ("*" f) || $2 == f {print $1}' "$ISO_DIR/SHA256SUMS")"
    if [ -n "$want" ]; then
        echo "Checking $ISO_BASE against SHA256SUMS..."
        [ "$(sha256sum < "$ISO" | cut -d' ' -f1)" = "$want" ] || die "ISO does not match $ISO_DIR/SHA256SUMS"
    fi
fi

VENDOR="$(cat "/sys/block/$NAME/device/vendor" 2>/dev/null | trim || true)"
MODEL="$(lsblk -dno MODEL "$DEV" | trim)"
SERIAL="$(lsblk -dno SERIAL "$DEV" | trim)"
SIZE="$(lsblk -dno SIZE "$DEV" | trim)"

echo
echo "This ERASES $DEV:"
echo "  model:   ${VENDOR:+$VENDOR }$MODEL"
echo "  size:    $SIZE ($DEV_BYTES bytes)"
echo "  serial:  ${SERIAL:-unknown}"
echo "  bus:     usb, removable"
[ "$DEV_ARG" = "$DEV" ] || echo "  given:   $DEV_ARG"
echo "  on it now:"
lsblk -o NAME,SIZE,FSTYPE,LABEL "$DEV" | sed 's/^/    /'
echo "and writes:"
echo "  $ISO"
echo "    $ISO_BYTES bytes, volume \"$(blkid -p -o value -s LABEL "$ISO" 2>/dev/null || echo '?')\""
for f in user-data meta-data; do
    echo "  $AUTOINSTALL/$f (sha256 $(sha256sum < "$AUTOINSTALL/$f" | cut -c1-16)...)"
done
echo
read -r -p "Type the device path ($DEV) to erase it: " confirm
[ "$confirm" = "$DEV" ] || die "aborted"

# ----- lock out udev and the automounter until we're done -----
exec {LOCK_FD}<"$DEV"
flock -n -x "$LOCK_FD" || die "$DEV is locked by another program; try again in a moment"
busy="$(in_use)"
[ -z "$busy" ] || die "$(printf '%s\n' "in use, refusing:" "$busy")"

MNT=""
cleanup() {
    if [ -n "$MNT" ]; then
        if mountpoint -q "$MNT"; then umount "$MNT" || true; fi
        rmdir "$MNT" 2>/dev/null || true
    fi
}
trap cleanup EXIT

echo "[1/5] Writing ISO (a few minutes)..."
dd if="$ISO" of="$DEV" bs=4M oflag=direct conv=fsync status=progress
sync

echo "[2/5] Adding $LABEL partition..."
sgdisk -e "$DEV"
sgdisk -n 0:0:+64M -t 0:0700 -c "0:$LABEL" "$DEV"
PART_NUM="$(sgdisk -p "$DEV" | awk -v l="$LABEL" '$NF == l {print $1}')"
[[ "$PART_NUM" =~ ^[0-9]+$ ]] || die "could not find exactly one $LABEL partition"
read -r FIRST LAST < <(sgdisk -i "$PART_NUM" "$DEV" |
    awk '/^First sector:/ {f = $3} /^Last sector:/ {l = $3} END {print f, l}')
[[ "$FIRST" =~ ^[0-9]+$ && "$LAST" =~ ^[0-9]+$ ]] || die "could not read the $LABEL partition's sectors"

echo "[3/5] Re-reading the partition table..."
busy="$(in_use)"
[ -z "$busy" ] || die "$(printf '%s\n' "something grabbed the stick:" "$busy")"
blockdev --rereadpt "$DEV" ||
    die "the kernel couldn't re-read $DEV's partition table (a partition is open); unmount it and re-run"
case "$NAME" in
    *[0-9]) PNAME="${NAME}p${PART_NUM}" ;;
    *) PNAME="${NAME}${PART_NUM}" ;;
esac
PART="/dev/$PNAME"
for _ in $(seq 1 20); do
    if [ -b "$PART" ]; then break; fi
    sleep 0.5
done
[ -b "$PART" ] || die "$PART did not appear"
# Format only if the kernel's partition is exactly the one sgdisk just made.
if [ "$(cat "/sys/block/$NAME/$PNAME/start" 2>/dev/null)" != "$FIRST" ] ||
    [ "$(cat "/sys/block/$NAME/$PNAME/size" 2>/dev/null)" != "$(( LAST - FIRST + 1 ))" ]; then
    die "the kernel's $PART is not the new $LABEL partition (sectors $FIRST-$LAST); unplug, replug and re-run"
fi

echo "[4/5] Formatting and copying autoinstall files..."
wipefs -q -a "$PART"
mkfs.fat -F 16 -n "$LABEL" "$PART" >/dev/null
MNT="$(mktemp -d)"
mount -t vfat "$PART" "$MNT"
cp "$AUTOINSTALL/user-data" "$AUTOINSTALL/meta-data" "$MNT/"
sync
umount "$MNT"

echo "[5/5] Reading it back..."
blockdev --flushbufs "$PART"
mount -t vfat -o ro "$PART" "$MNT"
cmp "$AUTOINSTALL/user-data" "$MNT/user-data" || die "user-data on the stick differs"
cmp "$AUTOINSTALL/meta-data" "$MNT/meta-data" || die "meta-data on the stick differs"
umount "$MNT"
rmdir "$MNT"
MNT=""
[ "$(blkid -p -o value -s LABEL "$PART")" = "$LABEL" ] || die "$PART does not probe as label $LABEL"
blockdev --flushbufs "$DEV"
ISO_SECT=$(( ISO_BYTES / 512 ))
END=$(( FIRST < ISO_SECT - 64 ? FIRST : ISO_SECT - 64 ))  # ISO's last 64 sectors: its own GPT backup
cmp --bytes=440 "$ISO" "$DEV" || die "MBR boot code differs from the ISO"
cmp --ignore-initial=$(( 64 * 512 )) --bytes=$(( (END - 64) * 512 )) "$ISO" "$DEV" ||
    die "the ISO partitions read back differently; the stick may be bad"
sgdisk -v "$DEV"

# ----- hand the stick back to udev -----
exec {LOCK_FD}<&-
udevadm trigger --action=change "/sys/class/block/$NAME" /sys/class/block/"$NAME"/"$NAME"* 2>/dev/null || true
udevadm settle --timeout=30 || true

echo
sgdisk -p "$DEV" | sed -n '/^Number/,$p'
blkid -p "$PART"
echo
echo "Stick ready. If the desktop mounted its volumes, eject it in Files"
echo "(or udisksctl unmount -b each partition, then udisksctl power-off -b $DEV) before unplugging."
echo "On the MS-01: plug the uplink and the stick, cold boot, F7, pick the USB entry for"
echo "partition 2, answer yes to the autoinstall prompt, walk away. It powers off when done."
echo "Pull the stick, power on, and setup starts on the console."
