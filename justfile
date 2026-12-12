default:
    @just --list

check:
    bash -n mkosi.finalize-rooster tests/*.sh
    gcc -fsyntax-only -Wall -Wextra -Werror rooster/mount-etc-overlay.c

build-image version="1.0.0":
    sudo mkosi --image-version={{version}} --force build
