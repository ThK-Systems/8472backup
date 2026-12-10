#!/bin/bash
set -euo pipefail

destination=$(realpath "$1")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

archive=blake3-1.0.12.tar.gz
curl --fail --silent --show-error --location \
    "https://files.pythonhosted.org/packages/3d/0a/9a90b16517890b7e16de25ad51bc9ce956d1ec288fed5975f9822845dfb4/$archive" \
    --output "$destination/$archive"
cd "$destination"
echo "6eca83e10558cd387d895bcad7b3202c84c92f03fa6d19d0dc63e98a9e8d0915  $archive" | sha256sum --check

tar -xzf "$destination/$archive" -C "$work"
cd "$work/blake3-1.0.12"
cargo vendor --locked --versioned-dirs vendor > vendor-config.toml
tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner \
    -czf "$destination/blake3-1.0.12-cargo-vendor.tar.gz" vendor vendor-config.toml
