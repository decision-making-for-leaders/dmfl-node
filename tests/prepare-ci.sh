#!/usr/bin/env bash
set -euo pipefail

if mkosi summary --json | jq -e '.Images[] | select(.Image == "main") | (.Profiles // []) | index("ssh-var-luks") != null' >/dev/null; then
  SSH_VAR_LUKS=true
else
  SSH_VAR_LUKS=false
fi
LUKS_PASSPHRASE=ci-test-passphrase

if [ -n "${GITHUB_ENV:-}" ]; then
  {
    echo "SSH_VAR_LUKS=$SSH_VAR_LUKS"
    echo "LUKS_PASSPHRASE=$LUKS_PASSPHRASE"
  } >> "$GITHUB_ENV"
fi

if [ ! -f mkosi.key ] || [ ! -f mkosi.crt ]; then
  mkosi genkey
fi

ssh-keygen -t ed25519 -f /tmp/ci_id_ed25519 -N ""
mkdir -p mkosi.extra/usr/share/dmfl/ssh-authorized-keys/root
chmod 755 mkosi.extra/usr/share/dmfl/ssh-authorized-keys/root
cp /tmp/ci_id_ed25519.pub mkosi.extra/usr/share/dmfl/ssh-authorized-keys/root/authorized_keys
chmod 644 mkosi.extra/usr/share/dmfl/ssh-authorized-keys/root/authorized_keys
if [ "$SSH_VAR_LUKS" = "true" ]; then
  mkdir -p mkosi.extra/efi/unlock
  cp /tmp/ci_id_ed25519.pub mkosi.extra/efi/unlock/authorized_keys
  chmod 644 mkosi.extra/efi/unlock/authorized_keys
fi

# Point sysupdate [Source] transfer definitions at the QEMU host HTTP server
sed -i 's|^Path=https://.*|Path=http://10.0.2.2:8000/|' mkosi.extra/usr/lib/sysupdate.d/*.transfer

# Enable serial console logging for headless QEMU CI builds only
mkdir -p mkosi.conf.d
printf '[Content]\nKernelCommandLine=console=ttyS0,115200n8\n' > mkosi.conf.d/99-ci.conf

# Lower zstd compression level for CI EROFS builds while preserving features
EROFS_OPTS=$(mkosi summary --json | jq -r '.Images[] | select(.Image == "main") | .Environment.SYSTEMD_REPART_MKFS_OPTIONS_EROFS // empty')
if [[ "$EROFS_OPTS" =~ level=[0-9]+ ]]; then
  CI_EROFS_OPTS=$(printf '%s' "$EROFS_OPTS" | sed -E 's/level=[0-9]+/level=1/')
  printf "\n[Build]\nEnvironment='SYSTEMD_REPART_MKFS_OPTIONS_EROFS=%s'\n" "$CI_EROFS_OPTS" >> mkosi.conf.d/99-ci.conf
fi
