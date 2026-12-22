#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
dotnet_bin="${AMM_DOTNET:-dotnet}"

case "$(uname -m)" in
    x86_64) host_rid=linux-x64 ;;
    aarch64) host_rid=linux-arm64 ;;
    *) echo "Unsupported Tomb Raider helper architecture" >&2; exit 1 ;;
esac
rid="${1:-$host_rid}"
case "$rid" in linux-x64|linux-arm64) ;; *) exit 1 ;; esac
output="$project_dir/publish/$rid"

mkdir -p "$project_dir/publish"
publish_dir="$(mktemp -d "$project_dir/publish/build.XXXXXX")"
trap 'rm -rf -- "$publish_dir"' EXIT
export DOTNET_CLI_TELEMETRY_OPTOUT=1
"$dotnet_bin" publish "$project_dir/trreboot-helper.csproj" -c Release \
    -r "$rid" --self-contained true -p:PublishSingleFile=true -o "$publish_dir"

dotnet_root="$(dirname "$(readlink -f "$(command -v "$dotnet_bin")")")"
cp "$dotnet_root/LICENSE.txt" "$publish_dir/LICENSE.dotnet"
cp "$dotnet_root/ThirdPartyNotices.txt" "$publish_dir/ThirdPartyNotices.dotnet"
rm -f "$publish_dir/"*.pdb
if [[ "$rid" = "$host_rid" ]]; then
    "$publish_dir/amethyst-trreboot" version
fi

rm -rf -- "$output"
mv -- "$publish_dir" "$output"
