#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
version="${1:?Pass the helper package version}"
destination="$(dirname -- "$project_dir")/$version"
mkdir -p "$destination"
for rid in linux-x64 linux-arm64; do
    "$project_dir/build.sh" "$rid"
    tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner \
        -C "$project_dir/publish/$rid" -cf - . | gzip -n > "$destination/$rid.tar.gz"
    sha256sum "$destination/$rid.tar.gz"
done
