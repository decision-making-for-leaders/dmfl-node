default:
    @just --list

check:
    bash -n mkosi.finalize-rooster tests/*.sh
    rustc --edition 2021 --emit=metadata -D warnings -o /tmp/mount-etc-overlay.rmeta rooster/mount-etc-overlay.rs && rm -f /tmp/mount-etc-overlay.rmeta

build-image version="1.0.0":
    sudo mkosi --image-version={{version}} --force build
