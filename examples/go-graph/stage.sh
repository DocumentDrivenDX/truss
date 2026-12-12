#!/bin/sh
# Pass the copy-only web directory or raw weft-wasm --features copy-only output.
set -eu
mkdir -p web/vendor/worker
if [ -d "$1" ]; then
  cp "$1"/weft_wasm.js "$1"/weft_wasm_bg.wasm web/vendor/
else
  wasm-bindgen --target web --no-typescript --out-name weft_wasm --out-dir web/vendor "${1:?supply the copy-only wasm}"
fi
dist=node_modules/@electric-sql/pglite/dist
cp "$dist"/worker/index.js web/vendor/worker/
cp "$dist"/index.js "$dist"/chunk-*.js "$dist"/*.wasm "$dist"/pglite.data web/vendor/
TZ=UTC LC_ALL=C bun build-replica.mjs
