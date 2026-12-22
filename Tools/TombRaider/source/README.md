# Tomb Raider archive helper

The archive and mod installer sources and filename indexes come from the MIT-licensed TrRebootModTools revision recorded in UPSTREAM.

Amethyst downloads the self-contained helper from the Resources branch when a Tomb Raider game is configured and reuses it across the trilogy. The Windows game editions are required for modding.

For development, check out the Resources branch, install the .NET 10 SDK and run `Tools/TombRaider/source/build.sh`. Set `AMM_TRREBOOT_HELPER` to the executable under `Tools/TombRaider/source/publish/linux-x64/` or `linux-arm64/` to use a local build.

To prepare a new helper release, run `Tools/TombRaider/source/package.sh VERSION` with a new version. This places both architecture packages under `Tools/TombRaider/VERSION/`. Update the version, sizes and checksums in `src/Utils/tomb_raider/helper.py` on the application branch to match the published packages.
