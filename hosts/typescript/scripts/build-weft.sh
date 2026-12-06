#!/bin/sh
# SPDX-License-Identifier: MIT OR Apache-2.0
# Generate the Weft WASM bindings for this host from the Weft checkout at
# ../../.weft (see hosts/README.md). Requires wasm-bindgen-cli 0.2.105.
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
weft="$here/../../.weft"
wasm="$weft/target/wasm32-unknown-unknown/release/weft_wasm.wasm"
(cd "$weft" && cargo build --release -p weft-wasm --target wasm32-unknown-unknown)
"${WASM_BINDGEN:-wasm-bindgen}" --target nodejs --out-dir "$here/weft" "$wasm"
