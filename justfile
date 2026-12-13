default:
    @just --list

check:
    bash -n mkosi.finalize-rooster tests/*.sh
    PYTHONDONTWRITEBYTECODE=1 python3 -m py_compile tests/bench-initrd.py

build-image version="1.0.0":
    sudo mkosi --image-version={{version}} --force build
