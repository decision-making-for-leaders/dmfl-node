default:
    @just --list

build-provision:
    cargo build --release --manifest-path iota-provision/Cargo.toml

test-provision:
    cargo test --manifest-path iota-provision/Cargo.toml

check:
    cargo test --manifest-path iota-provision/Cargo.toml
    bash -n tests/*.sh

provision *args: build-provision
    sudo ./iota-provision/target/release/iota-provision {{args}}

build-image version="1.0.0":
    sudo mkosi --image-version={{version}} --force build

clean:
    cargo clean --manifest-path iota-provision/Cargo.toml
