#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."

# Verified with rustup 1.29.3, rustc 1.84.0 (9fc6b4312) and cargo 1.84.0 (66221abde).
toolchain=1.84.0
target=wasm32-wasip1
target_dir=$(mktemp -d)
trap 'rm -rf -- "$target_dir"' EXIT
rustc +"$toolchain" --version
cargo +"$toolchain" --version
registry=$(cd -- "${CARGO_HOME:-$HOME/.cargo}" && pwd -P)
printf -v archive_flags '%s\x1f%s' "--remap-path-prefix=$registry=/cargo" "--remap-path-prefix=$PWD=/src"
export CARGO_ENCODED_RUSTFLAGS="$archive_flags"
cargo +"$toolchain" build --manifest-path wasm_tools/table_render/Cargo.toml \
    --locked --release --target "$target" --target-dir "$target_dir"
mkdir -p tools/bin
module="$target_dir/$target/release/orch_table_render.wasm"
if command -v wasm-opt >/dev/null; then
    wasm-opt --version
    wasm-opt -Os "$module" -o tools/bin/orch_table_render.wasm
else
    install -m 0644 "$module" tools/bin/orch_table_render.wasm
fi
