#!/usr/bin/env bash
set -euo pipefail

packaging_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_dir=$(cd -- "$packaging_dir/../.." && pwd)
output_dir=${1:?Usage: build-collection.sh OUTPUT_DIR}
mkdir -p -- "$output_dir"

work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT

mkdir "$work_dir/collection"
cp -a "$repo_dir/ansible-collection/"{galaxy.yml,README.md,examples,meta,plugins} "$work_dir/collection/"
install -m 0644 "$repo_dir/LICENSE" "$work_dir/collection/LICENSE"
ANSIBLE_HOME="$work_dir/ansible-home" ansible-galaxy collection build "$work_dir/collection" --output-path "$output_dir" --force
