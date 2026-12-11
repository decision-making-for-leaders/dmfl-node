#!/usr/bin/env bash
set -euo pipefail

SIG_SIZE="1M"
VERITY_SIZE="256M"
ROOT_SIZE="3G"
TARGET=""
VERSION=""
IMAGE_URL=""
IMAGE_FILE=""
SKIP_FLASH=false
SSH_UNLOCK_KEY=""
LUKS_PASSPHRASE_FILE=""
NO_LUKS=false
ASSUME_YES=false

TMPDIR_WORK=""
MOUNT_DIR=""
LUKS_MAPPER=""

usage() {
  cat <<'EOF'
Usage: provision-target.sh --target <device> [IMAGE SOURCE] [OPTIONS]

Flash a dmfl_os raw image onto a target disk, enlarge Slot A (verity-sig,
verity, root), create matching Slot B (_empty) partitions and /var (LUKS2 + XFS),
and optionally install an initrd unlock SSH public key on the ESP.

Image source (pick exactly one):
  --version <tag|latest>      Release tag (e.g. 20261207) or "latest" to resolve
                              the latest GitHub release tag automatically; downloads:
                              https://github.com/decision-making-for-leaders/dmfl-node/releases/download/<tag>/dmfl_<tag>_x86-64.raw.zst
  --image-url <url>           Custom URL to a .raw.zst or .raw image
  --image-file <path>         Local .raw.zst or .raw image file
  --skip-flash                Skip flashing (use image already written to --target)

Required:
  --target <device>           Target block device (e.g. /dev/sda or /dev/nvme0n1)

Options:
  --sig-size <size>           Slot A & B root-verity-sig size (default: 1M, max: 4M)
  --verity-size <size>        Slot A & B root-verity size (default: 256M)
  --root-size <size>          Slot A & B root size (default: 4G)
  --ssh-unlock-key <path>     SSH public key to install at <ESP>/unlock/authorized_keys
  --luks-passphrase-file <p>  Passphrase file for LUKS2 /var (prompts interactively if omitted)
  --no-luks                   Format /var as plain XFS instead of LUKS2 + XFS
  --yes                       Skip interactive confirmation prompt
  -h, --help                  Show this help message and exit
EOF
}

die() {
  echo "Error: $*" >&2
  exit 1
}

cleanup() {
  local rc=$?
  set +e
  if [ -n "$MOUNT_DIR" ] && mountpoint -q "$MOUNT_DIR" 2>/dev/null; then
    umount "$MOUNT_DIR"
  fi
  if [ -n "$LUKS_MAPPER" ] && [ -e "/dev/mapper/$LUKS_MAPPER" ]; then
    cryptsetup close "$LUKS_MAPPER"
  fi
  if [ -n "$TMPDIR_WORK" ] && [ -d "$TMPDIR_WORK" ]; then
    rm -rf "$TMPDIR_WORK"
  fi
  exit "$rc"
}
trap cleanup EXIT

part_dev() {
  local dev="$1"
  local num="$2"
  if [[ "$dev" =~ [0-9]$ ]]; then
    printf '%sp%s\n' "$dev" "$num"
  else
    printf '%s%s\n' "$dev" "$num"
  fi
}

size_to_bytes() {
  local val="$1"
  local num unit
  if [[ ! "$val" =~ ^([0-9]+)([KkMmGgTtPp])?$ ]]; then
    die "Invalid size specification: '$val' (expected e.g. 16M, 256M, 4G)"
  fi
  num="${BASH_REMATCH[1]}"
  unit="${BASH_REMATCH[2]^^}"
  case "$unit" in
    "")  echo "$num" ;;
    K)   echo $((num * 1024)) ;;
    M)   echo $((num * 1024 * 1024)) ;;
    G)   echo $((num * 1024 * 1024 * 1024)) ;;
    T)   echo $((num * 1024 * 1024 * 1024 * 1024)) ;;
    P)   echo $((num * 1024 * 1024 * 1024 * 1024 * 1024)) ;;
  esac
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "Required command not found: $1"
}

get_sgdisk_field() {
  local part_num="$1"
  local field="$2"
  sgdisk -i "$part_num" "$TARGET" | awk -F': ' -v k="$field" '$1 ~ k {print $2; exit}'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --target)
      [ $# -ge 2 ] || die "--target requires an argument"
      TARGET="$2"
      shift 2
      ;;
    --version)
      [ $# -ge 2 ] || die "--version requires an argument"
      VERSION="$2"
      shift 2
      ;;
    --image-url)
      [ $# -ge 2 ] || die "--image-url requires an argument"
      IMAGE_URL="$2"
      shift 2
      ;;
    --image-file)
      [ $# -ge 2 ] || die "--image-file requires an argument"
      IMAGE_FILE="$2"
      shift 2
      ;;
    --skip-flash)
      SKIP_FLASH=true
      shift
      ;;
    --sig-size)
      [ $# -ge 2 ] || die "--sig-size requires an argument"
      SIG_SIZE="$2"
      shift 2
      ;;
    --verity-size)
      [ $# -ge 2 ] || die "--verity-size requires an argument"
      VERITY_SIZE="$2"
      shift 2
      ;;
    --root-size)
      [ $# -ge 2 ] || die "--root-size requires an argument"
      ROOT_SIZE="$2"
      shift 2
      ;;
    --ssh-unlock-key)
      [ $# -ge 2 ] || die "--ssh-unlock-key requires an argument"
      SSH_UNLOCK_KEY="$2"
      shift 2
      ;;
    --luks-passphrase-file)
      [ $# -ge 2 ] || die "--luks-passphrase-file requires an argument"
      LUKS_PASSPHRASE_FILE="$2"
      shift 2
      ;;
    --no-luks)
      NO_LUKS=true
      shift
      ;;
    --yes)
      ASSUME_YES=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (see --help)"
      ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "Must be run as root"
[ -n "$TARGET" ] || die "--target is required (see --help)"
[ -b "$TARGET" ] || die "Target is not a block device: $TARGET"

source_count=0
[ -n "$VERSION" ] && source_count=$((source_count + 1))
[ -n "$IMAGE_URL" ] && source_count=$((source_count + 1))
[ -n "$IMAGE_FILE" ] && source_count=$((source_count + 1))
$SKIP_FLASH && source_count=$((source_count + 1))

if [ "$source_count" -ne 1 ]; then
  die "Specify exactly one of --version, --image-url, --image-file, or --skip-flash"
fi

if [ -n "$IMAGE_FILE" ] && [ ! -r "$IMAGE_FILE" ]; then
  die "Image file not readable: $IMAGE_FILE"
fi

if $NO_LUKS && [ -n "$LUKS_PASSPHRASE_FILE" ]; then
  die "--no-luks cannot be combined with --luks-passphrase-file"
fi

if [ -n "$LUKS_PASSPHRASE_FILE" ] && [ ! -r "$LUKS_PASSPHRASE_FILE" ]; then
  die "LUKS passphrase file not readable: $LUKS_PASSPHRASE_FILE"
fi

if [ -n "$SSH_UNLOCK_KEY" ] && [ ! -r "$SSH_UNLOCK_KEY" ]; then
  die "SSH unlock public key file not readable: $SSH_UNLOCK_KEY"
fi

SIG_BYTES=$(size_to_bytes "$SIG_SIZE")
if [ "$SIG_BYTES" -gt $((4 * 1024 * 1024)) ]; then
  die "--sig-size ($SIG_SIZE) exceeds systemd's 4M limit for root-verity-sig partitions"
fi
VERITY_BYTES=$(size_to_bytes "$VERITY_SIZE")
ROOT_BYTES=$(size_to_bytes "$ROOT_SIZE")

for cmd in sgdisk partprobe udevadm dd mkfs.xfs mount umount lsblk blockdev awk sed grep tr; do
  require_cmd "$cmd"
done
if [ -n "$VERSION" ]; then
  require_cmd curl
  require_cmd zstd
  if [ "$VERSION" = "latest" ]; then
    latest_url=$(curl -fsSL -o /dev/null -w '%{url_effective}' \
      "https://github.com/decision-making-for-leaders/dmfl-node/releases/latest") \
      || die "Failed to resolve latest GitHub release tag"
    latest_url="${latest_url%/}"
    resolved_tag="${latest_url##*/}"
    if [ -z "$resolved_tag" ] || [ "$resolved_tag" = "latest" ] || [ "$resolved_tag" = "releases" ]; then
      die "Could not resolve latest release tag from URL: $latest_url"
    fi
    VERSION="$resolved_tag"
  fi
  IMAGE_URL="https://github.com/decision-making-for-leaders/dmfl-node/releases/download/${VERSION}/dmfl_${VERSION}_x86-64.raw.zst"
fi
if [ -n "$IMAGE_URL" ]; then
  require_cmd curl
  [[ "$IMAGE_URL" == *.zst ]] && require_cmd zstd
fi
if [ -n "$IMAGE_FILE" ] && [[ "$IMAGE_FILE" == *.zst ]]; then
  require_cmd zstd
fi
if ! $NO_LUKS; then
  require_cmd cryptsetup
fi

# Ensure nothing on the target device is currently mounted.
mounted_paths=$(
  { lsblk -nr -o MOUNTPOINTS "$TARGET" 2>/dev/null || lsblk -nr -o MOUNTPOINT "$TARGET"; } \
    | awk 'NF { print }'
)
if [ -n "$mounted_paths" ]; then
  die "Target $TARGET has mounted filesystems:\n$mounted_paths"
fi

echo "Target device : $TARGET"
if $SKIP_FLASH; then
  echo "Image source  : (skipping flash; using existing disk contents)"
elif [ -n "$IMAGE_URL" ]; then
  echo "Image source  : $IMAGE_URL"
else
  echo "Image source  : $IMAGE_FILE"
fi
echo "Slot A/B sizes: sig=${SIG_SIZE}, verity=${VERITY_SIZE}, root=${ROOT_SIZE}"
if $NO_LUKS; then
  echo "/var format   : plain XFS (--no-luks)"
else
  echo "/var format   : LUKS2 + XFS"
fi
[ -n "$SSH_UNLOCK_KEY" ] && echo "Unlock SSH key: $SSH_UNLOCK_KEY"

if ! $ASSUME_YES; then
  echo ""
  echo "WARNING: This will modify partitions and overwrite data on $TARGET."
  read -r -p "Type YES to continue: " confirm
  [ "$confirm" = "YES" ] || die "Aborted by user"
fi

TMPDIR_WORK=$(mktemp -d /tmp/dmfl-provision.XXXXXX)

if ! $SKIP_FLASH; then
  echo "==> Flashing image to $TARGET..."
  if [ -n "$IMAGE_URL" ]; then
    if [[ "$IMAGE_URL" == *.zst ]]; then
      curl -fsSL "$IMAGE_URL" \
        | zstd -dc \
        | dd of="$TARGET" bs=4M iflag=fullblock status=progress conv=fsync oflag=direct
    else
      curl -fsSL "$IMAGE_URL" \
        | dd of="$TARGET" bs=4M iflag=fullblock status=progress conv=fsync oflag=direct
    fi
  else
    if [[ "$IMAGE_FILE" == *.zst ]]; then
      zstd -dc "$IMAGE_FILE" \
        | dd of="$TARGET" bs=4M iflag=fullblock status=progress conv=fsync oflag=direct
    else
      dd if="$IMAGE_FILE" of="$TARGET" bs=4M status=progress conv=fsync oflag=direct
    fi
  fi
fi

echo "==> Relocating backup GPT header..."
sgdisk -e "$TARGET"
partprobe "$TARGET"
udevadm settle

P1_DEV=$(part_dev "$TARGET" 1)
P2_DEV=$(part_dev "$TARGET" 2)
P3_DEV=$(part_dev "$TARGET" 3)
P4_DEV=$(part_dev "$TARGET" 4)
P5_DEV=$(part_dev "$TARGET" 5)

for p in "$P1_DEV" "$P2_DEV" "$P3_DEV" "$P4_DEV"; do
  [ -b "$p" ] || die "Expected partition $p not found on $TARGET"
done
if [ -b "$P5_DEV" ]; then
  die "Partition $P5_DEV already exists; refusing to overwrite existing Slot B / /var layout"
fi

P2_TYPE=$(get_sgdisk_field 2 "Partition GUID code" | awk '{print $1}')
P2_UUID=$(get_sgdisk_field 2 "Partition unique GUID")
P2_NAME=$(get_sgdisk_field 2 "Partition name" | tr -d "'")

P3_TYPE=$(get_sgdisk_field 3 "Partition GUID code" | awk '{print $1}')
P3_UUID=$(get_sgdisk_field 3 "Partition unique GUID")
P3_NAME=$(get_sgdisk_field 3 "Partition name" | tr -d "'")

P4_TYPE=$(get_sgdisk_field 4 "Partition GUID code" | awk '{print $1}')
P4_UUID=$(get_sgdisk_field 4 "Partition unique GUID")
P4_NAME=$(get_sgdisk_field 4 "Partition name" | tr -d "'")

for val in "$P2_TYPE" "$P2_UUID" "$P2_NAME" "$P3_TYPE" "$P3_UUID" "$P3_NAME" "$P4_TYPE" "$P4_UUID" "$P4_NAME"; do
  [ -n "$val" ] || die "Failed to parse GPT metadata for partitions 2-4 on $TARGET"
done

P2_CUR_BYTES=$(blockdev --getsize64 "$P2_DEV")
P3_CUR_BYTES=$(blockdev --getsize64 "$P3_DEV")
P4_CUR_BYTES=$(blockdev --getsize64 "$P4_DEV")

[ "$SIG_BYTES" -ge "$P2_CUR_BYTES" ] || die "--sig-size ($SIG_SIZE) is smaller than current partition 2 ($P2_CUR_BYTES bytes)"
[ "$VERITY_BYTES" -ge "$P3_CUR_BYTES" ] || die "--verity-size ($VERITY_SIZE) is smaller than current partition 3 ($P3_CUR_BYTES bytes)"
[ "$ROOT_BYTES" -ge "$P4_CUR_BYTES" ] || die "--root-size ($ROOT_SIZE) is smaller than current partition 4 ($P4_CUR_BYTES bytes)"

echo "==> Backing up Slot A partitions (2, 3, 4) to $TMPDIR_WORK..."
dd if="$P2_DEV" of="$TMPDIR_WORK/p2.img" bs=4M status=progress
dd if="$P3_DEV" of="$TMPDIR_WORK/p3.img" bs=4M status=progress
dd if="$P4_DEV" of="$TMPDIR_WORK/p4.img" bs=4M status=progress

echo "==> Recreating Slot A partitions (2: +${SIG_SIZE}, 3: +${VERITY_SIZE}, 4: +${ROOT_SIZE})..."
sgdisk -d 2 -d 3 -d 4 "$TARGET"
sgdisk \
  -n "2:0:+${SIG_SIZE}"    -t "2:${P2_TYPE}" -u "2:${P2_UUID}" -c "2:${P2_NAME}" \
  -n "3:0:+${VERITY_SIZE}" -t "3:${P3_TYPE}" -u "3:${P3_UUID}" -c "3:${P3_NAME}" \
  -n "4:0:+${ROOT_SIZE}"   -t "4:${P4_TYPE}" -u "4:${P4_UUID}" -c "4:${P4_NAME}" \
  "$TARGET"
partprobe "$TARGET"
udevadm settle

echo "==> Restoring Slot A data..."
P2_NEW_BYTES=$(blockdev --getsize64 "$P2_DEV")
dd if=/dev/zero of="$P2_DEV" bs=1M count="$P2_NEW_BYTES" iflag=count_bytes conv=fsync status=none
dd if="$TMPDIR_WORK/p2.img" of="$P2_DEV" bs=4M conv=fsync status=progress
dd if="$TMPDIR_WORK/p3.img" of="$P3_DEV" bs=4M conv=fsync status=progress
dd if="$TMPDIR_WORK/p4.img" of="$P4_DEV" bs=4M conv=fsync status=progress
rm -f "$TMPDIR_WORK/p2.img" "$TMPDIR_WORK/p3.img" "$TMPDIR_WORK/p4.img"

echo "==> Creating Slot B (_empty) and /var partitions..."
sgdisk \
  -n "5:0:+${SIG_SIZE}"    -t 5:41092b05-9fc8-4523-994f-2def0408b176 -c 5:_empty \
  -n "6:0:+${VERITY_SIZE}" -t 6:2c7357ed-ebd2-46d9-aec1-23d437ec2bf5 -c 6:_empty \
  -n "7:0:+${ROOT_SIZE}"   -t 7:4f68bce3-e8cd-4db1-96e7-fbcaf984b709 -c 7:_empty \
  -n 8:0:0                 -t 8:4d21b016-b534-45c2-a9fb-5c16e091fd2d -c 8:var \
  "$TARGET"
partprobe "$TARGET"
udevadm settle

P8_DEV=$(part_dev "$TARGET" 8)
[ -b "$P8_DEV" ] || die "Expected /var partition $P8_DEV not found"

MOUNT_DIR="$TMPDIR_WORK/mnt"
mkdir -p "$MOUNT_DIR"

if $NO_LUKS; then
  echo "==> Formatting $P8_DEV as XFS..."
  mkfs.xfs -f "$P8_DEV"
  mount "$P8_DEV" "$MOUNT_DIR"
else
  echo "==> Formatting $P8_DEV as LUKS2 + XFS..."
  LUKS_MAPPER="dmfl-var-$$"
  if [ -n "$LUKS_PASSPHRASE_FILE" ]; then
    cryptsetup luksFormat --type luks2 --batch-mode --key-file "$LUKS_PASSPHRASE_FILE" "$P8_DEV"
    cryptsetup open --key-file "$LUKS_PASSPHRASE_FILE" "$P8_DEV" "$LUKS_MAPPER"
  else
    cryptsetup luksFormat --type luks2 --batch-mode --verify-passphrase "$P8_DEV"
    cryptsetup open "$P8_DEV" "$LUKS_MAPPER"
  fi
  mkfs.xfs "/dev/mapper/$LUKS_MAPPER"
  mount "/dev/mapper/$LUKS_MAPPER" "$MOUNT_DIR"
fi

mkdir -p "$MOUNT_DIR/home" "$MOUNT_DIR/opt" "$MOUNT_DIR/roothome" "$MOUNT_DIR/mnt" "$MOUNT_DIR/srv"
umount "$MOUNT_DIR"

if [ -n "$LUKS_MAPPER" ]; then
  cryptsetup close "$LUKS_MAPPER"
  LUKS_MAPPER=""
fi

if [ -n "$SSH_UNLOCK_KEY" ]; then
  echo "==> Installing initrd SSH unlock key onto ESP ($P1_DEV)..."
  mount "$P1_DEV" "$MOUNT_DIR"
  mkdir -p "$MOUNT_DIR/unlock"
  cp "$SSH_UNLOCK_KEY" "$MOUNT_DIR/unlock/authorized_keys"
  chmod 700 "$MOUNT_DIR/unlock"
  chmod 600 "$MOUNT_DIR/unlock/authorized_keys"
  umount "$MOUNT_DIR"
fi

echo ""
echo "==> Provisioning complete! Final partition layout:"
lsblk -o NAME,SIZE,PARTLABEL,PARTTYPE,PARTUUID "$TARGET"

echo ""
if $NO_LUKS; then
  echo "Next: reboot the server. Once booted, SSH in on port 2222."
else
  echo "Next: reboot the server, then unlock /var in initrd via:"
  echo "  ssh -p 2222 root@<server-ip>"
fi
