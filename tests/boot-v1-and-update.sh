#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=tests/lib.sh
source "$SCRIPT_DIR/lib.sh"

# Copy writable OVMF_VARS so UEFI boot entries persist across reboots
cp /usr/share/OVMF/OVMF_VARS_4M.fd ./ovmf_vars.fd

QEMU_PID=""
PASS_FILE=""
cleanup() {
  if [ -n "$PASS_FILE" ]; then rm -f "$PASS_FILE"; fi
  if [ -n "$QEMU_PID" ]; then kill "$QEMU_PID" 2>/dev/null || true; fi
}
trap cleanup EXIT

PROVISION_ARGS=(
  --target ./disk-test.raw
  --ssh-key /tmp/ci_id_ed25519.pub
)
if [ "${SSH_VAR_LUKS:-false}" = "true" ]; then
  PASS_FILE=$(mktemp /tmp/ci-luks-pass.XXXXXX)
  chmod 0600 "$PASS_FILE"
  printf '%s' "$LUKS_PASSPHRASE" > "$PASS_FILE"
  PROVISION_ARGS+=(--luks-passphrase-file "$PASS_FILE")
else
  PROVISION_ARGS+=(--no-luks)
fi

PROVISION_BIN="$SCRIPT_DIR/../iota-provision/target/release/iota-provision"
if [ ! -x "$PROVISION_BIN" ]; then
  cargo build --release --manifest-path "$SCRIPT_DIR/../iota-provision/Cargo.toml"
fi
sudo "$PROVISION_BIN" "${PROVISION_ARGS[@]}"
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

# 1. Verify initrd systemd-repart did not run (partitioning happens offline via iota-provision)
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
