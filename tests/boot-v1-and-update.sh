#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=tests/lib.sh
source "$SCRIPT_DIR/lib.sh"

# Copy writable OVMF_VARS so UEFI boot entries persist across reboots
cp /usr/share/OVMF/OVMF_VARS_4M.fd ./ovmf_vars.fd

QEMU_PID=""
PASS_FILE=""
REPART_DIR=""
LOOP_DEV=""
cleanup() {
  if [ -n "$PASS_FILE" ]; then rm -f "$PASS_FILE"; fi
  if [ -n "$LOOP_DEV" ]; then sudo losetup -d "$LOOP_DEV" 2>/dev/null || true; fi
  if [ -n "$REPART_DIR" ]; then rm -rf "$REPART_DIR"; fi
  if [ -n "$QEMU_PID" ]; then kill "$QEMU_PID" 2>/dev/null || true; fi
}
trap cleanup EXIT

ROOT_SLOT_SIZE_MIB=$(sed -nE 's/^Environment=ROOT_SLOT_SIZE_MIB=([0-9]+)$/\1/p' "$SCRIPT_DIR/../mkosi.slot-size.conf" | head -n 1)
ROOT_SLOT_SIZE_MIB="${ROOT_SLOT_SIZE_MIB:-2048}"
VERITY_MIB=$(( (ROOT_SLOT_SIZE_MIB + 63) / 64 ))
if [ "$VERITY_MIB" -lt 16 ]; then
  VERITY_MIB=16
fi

REPART_DIR=$(mktemp -d /tmp/ci-repart.XXXXXX)
cat > "$REPART_DIR/00-esp.conf" <<'EOF'
[Partition]
Type=esp
SizeMinBytes=512M
SizeMaxBytes=1G
EOF
cat > "$REPART_DIR/10-root-verity-sig.conf" <<'EOF'
[Partition]
Type=root-verity-sig
ReadOnly=yes
SizeMinBytes=16K
SizeMaxBytes=16K
EOF
cat > "$REPART_DIR/11-root-verity.conf" <<EOF
[Partition]
Type=root-verity
ReadOnly=yes
SizeMinBytes=${VERITY_MIB}M
SizeMaxBytes=${VERITY_MIB}M
EOF
cat > "$REPART_DIR/12-root.conf" <<EOF
[Partition]
Type=root
ReadOnly=yes
SizeMinBytes=${ROOT_SLOT_SIZE_MIB}M
SizeMaxBytes=${ROOT_SLOT_SIZE_MIB}M
EOF
cat > "$REPART_DIR/20-root-verity-sig.conf" <<'EOF'
[Partition]
Type=root-verity-sig
Label=_empty
ReadOnly=yes
SizeMinBytes=16K
SizeMaxBytes=16K
EOF
cat > "$REPART_DIR/21-root-verity.conf" <<EOF
[Partition]
Type=root-verity
Label=_empty
ReadOnly=yes
SizeMinBytes=${VERITY_MIB}M
SizeMaxBytes=${VERITY_MIB}M
EOF
cat > "$REPART_DIR/22-root.conf" <<EOF
[Partition]
Type=root
Label=_empty
ReadOnly=yes
SizeMinBytes=${ROOT_SLOT_SIZE_MIB}M
SizeMaxBytes=${ROOT_SLOT_SIZE_MIB}M
EOF

ENCRYPT_LINE=""
REPART_ARGS=(--dry-run=no --definitions="$REPART_DIR")
if [ "${SSH_VAR_LUKS:-false}" = "true" ]; then
  PASS_FILE=$(mktemp /tmp/ci-luks-pass.XXXXXX)
  chmod 0600 "$PASS_FILE"
  printf '%s' "$LUKS_PASSPHRASE" > "$PASS_FILE"
  ENCRYPT_LINE="Encrypt=key-file"$'\n'
  REPART_ARGS+=(--key-file="$PASS_FILE")
fi
cat > "$REPART_DIR/50-var.conf" <<EOF
[Partition]
Type=var
Label=var
Format=xfs
${ENCRYPT_LINE}SizeMinBytes=300M
GrowFileSystem=yes
MakeDirectories=/home /opt /roothome /mnt /srv
EOF

LOOP_DEV=$(sudo losetup -Pf --show ./disk-test.raw)
sudo systemd-repart "${REPART_ARGS[@]}" "$LOOP_DEV"
sudo losetup -d "$LOOP_DEV"
LOOP_DEV=""
rm -rf "$REPART_DIR"
REPART_DIR=""
if [ -n "$PASS_FILE" ]; then
  rm -f "$PASS_FILE"
  PASS_FILE=""
fi

start_qemu /tmp/serial-boot1.log /tmp/serial-boot1.sock -no-reboot

if [ "${SSH_VAR_LUKS:-false}" = "true" ]; then
  echo "Unlocking /var via initrd SSH for v1.0.0..."
  unlock_var_ssh 45 /tmp/serial-boot1.log "$LUKS_PASSPHRASE"
fi

echo "Waiting for v1.0.0 guest SSH..."
if ! wait_ssh 60 /tmp/serial-boot1.log; then
  capture_serial_diagnostics /tmp/serial-boot1.sock /tmp/guest-diag-boot1.txt
  exit 1
fi
capture_guest_diagnostics /tmp/guest-diag-boot1.txt

# 1. Verify initrd systemd-repart did not run (partitioning happens offline via systemd-repart)
ssh_guest '! systemctl is-active --quiet systemd-repart.service'

# 2. Verify the partition table actually has the '_empty' B slots and /var
ssh_guest "lsblk -o NAME,PARTLABEL,PARTTYPE,PARTUUID,SIZE"
ssh_guest "blkid -t PARTLABEL=${IMAGE_ID}_1.0.0_verity_sig"
ssh_guest "blkid -t PARTLABEL=_empty"
ssh_guest 'test "$(lsblk -rn -o PARTLABEL | grep -cx _empty)" -eq 3'

# 3. Verify persistent /var, volatile /etc overlay, Tier 1 identity, and write test markers
verify_mounts_and_selinux
wait_boot_health
ssh_guest '
  set -euo pipefail
  ! ls /etc/ssh/ssh_host_* >/dev/null 2>&1
  test -s /var/lib/ssh/ssh_host_ed25519_key.pub
  test -s /etc/machine-id
'
ssh_guest 'cat /etc/machine-id' | tee /tmp/machine-id-v100.txt
ssh_guest 'cat /var/lib/ssh/ssh_host_ed25519_key.pub' | tee /tmp/ssh-hostkey-v100.txt
ssh_guest 'mkdir -p /var/lib && echo "var-persisted-from-1.0.0" > /var/lib/persist-test'
ssh_guest 'echo "ephemeral-from-1.0.0" > /etc/ephemeral-etc-test'

# 3b. WireGuard: image-baked wg0 is inert without a credential, then comes up
#     after per-host provisioning (secret on /var/lib/credstore.encrypted,
#     address managed under /var/lib/iota/site/).
ssh_guest '! ip link show wg0 >/dev/null 2>&1'
ssh_guest '/usr/libexec/iota-wg-provision 10.100.0.10/24'
wait_wg0 10.100.0.10/24
ssh_guest 'wg show wg0 public-key' | tee /tmp/wg0-pubkey-v100.txt
ssh_guest '/usr/libexec/iota-site status | grep -qx "current: gens/1"'

# A hostname-only update must retain the current generation's WireGuard address.
ssh_guest '/usr/libexec/iota-site stage --hostname ci-node.dmfl.example --tries 3 --force'
ssh_guest '
  set -euo pipefail
  test "$(cat /var/lib/iota/site/pending/hostname)" = "ci-node.dmfl.example"
  grep -qx "Address=10.100.0.10/24" /var/lib/iota/site/pending/wg0-address.conf
'

# Record how the ESP is mounted on the running v1.0.0 system (useful for debugging UUID mismatches)
ssh_guest 'findmnt /efi; blkid | grep -i vfat; cat /etc/fstab 2>/dev/null || true' | tee /tmp/guest-esp-v100.txt

# 4. Verify systemd-sysupdate sees the empty slot and the remote v1.0.1 update
ssh_guest "/usr/lib/systemd/systemd-sysupdate components"
ssh_guest "/usr/lib/systemd/systemd-sysupdate list --verify=no"

# 5. Run the update and verify '_empty' became '${IMAGE_ID}_1.0.1' and boot-counted UKI exists
ssh_guest "/usr/lib/systemd/systemd-sysupdate update --verify=no"
ssh_guest "lsblk -o NAME,PARTLABEL,PARTUUID,SIZE"
ssh_guest "blkid -t PARTLABEL=${IMAGE_ID}_1.0.1_verity_sig"
ssh_guest "ESP_DIR=\$(bootctl --print-esp-path) && ls -la \"\$ESP_DIR/EFI/Linux/\" && test -f \"\$ESP_DIR/EFI/Linux/${IMAGE_ID}_1.0.1_x86-64+3-0.efi\""

# Power off cleanly so filesystems and EFI vars flush
poweroff_guest "$QEMU_PID"
