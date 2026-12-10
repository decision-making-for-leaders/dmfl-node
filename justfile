default:
    @just --list

check:
    bash -n tests/*.sh

build-image version="1.0.0":
    sudo mkosi --image-version={{version}} --force build
