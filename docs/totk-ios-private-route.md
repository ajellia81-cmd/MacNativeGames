# TOTK 1.4.3 private preparation and delivery

The draft workflow remains disabled behind the protected main ref, the
`totk-ios-manual` approval environment and the unset `TOTK_PRIVATE_ROUTE_READY`
variable. The public macOS job builds the exporter from pinned source, exports
from authenticated rewritten modules and runtime tables, and compiles and
packages the device binary. It does not run the private producer.

## What creates the prepared bundle

The existing input draft has nine split 7z volumes and a separate update NSP.
It is not a prepared bundle. `produce` is an offline entry point for a trusted,
private Apple Silicon host with a fresh work directory and an already verified,
seekable 1.0.0 XCI from the split archive. It also needs the original 1.4.3 NSP,
the user's key file, the directory of unpacked firmware NCAs, and the approved
ICNS copy. These stay on the private side. The work volume must have 60 GiB free
after the original inputs are placed. This path does not upload anything.

```sh
bash scripts/totk-ios-private-route.sh produce "$PRIVATE_WORK" "$PINNED_PORT" \
  --base "$BASE_XCI" --update "$UPDATE_NSP" --keys "$KEY_FILE" \
  --firmware "$FIRMWARE_DIR" --icon "$APPROVED_ICNS" \
  --output "$PRIVATE_OUTPUT/totk-v143-prepared.tar.gz"
```

The producer calls the pinned `build_app.py` stages to verify the update ExeFS,
rewrite ARM64 modules, verify fonts and the merged RomFS, and build overlays,
runtime tables and the startup shader seed. It authenticates the approved icon
and writes the archive SHA-256. Its existing full-image fallback retains the
verified full RomFS on the private volume for separate device preparation.
Apple Silicon remains necessary for that fallback's current shader translator.

PR #2 adds a Linux split archive and BKTR path in
`games/totk/scripts/extract_update_romfs.py`. The script
`make_romfs_patches.py --version v143 --print-selection` emits the exact three
paths for the first overlay. Give that JSON to the extractor's
`--stream-selection` and point `make_romfs_patches.py --romfs` at the resulting
verified directory. The overlay reads only those authenticated files.
`prepare_romfs_backend.py` can generate the native index from the verified
index without storing the image. The output resolution overlay still opens
the full image to get the heap definition and dictionary pack. The current
startup shader inventory for TOTK examines every indexed file and its
translator is the pinned macOS ARM64 NativeAOT executable. A complete Linux
producer and the full device runtime data are still separate work.

The offline `pack` command can compress a complete prepared work tree on Linux
once those inputs exist. It expects the same `source-work/totk` layout.
Neither exporter output nor the native host binary is accepted in the bundle.

```sh
bash scripts/totk-ios-private-route.sh pack "$PRIVATE_WORK" \
  --icon "$APPROVED_ICNS" --output "$PRIVATE_OUTPUT/totk-v143-prepared.tar.gz"
```

## Public runner input and private output

The archive contains rewritten modules and fixups, runtime tables and metadata,
RomFS indexes, overlays, startup shader sources and reflection, shared fonts,
and the approved icon and display name. No original XCI/NSP/NCA, 7z volumes,
firmware NCAs, keys, ExeFS, host executables, logs or complete RomFS are staged.
The phone expects its runtime RomFS separately in `Documents/GameData`.

The token-free setup builds the pinned `build/totk-native-v143` Make target
from public source and prepares the iOS libraries. With both token steps
isolated, the exporter reads `runtime-tables.bin` and the rewritten modules,
checks the module hashes, relocates and patches, then writes the text and
patch segments before the boot path in `runtime/loader.c`. The new step
generates the local export manifest for the existing `build_ipa.py` verifier.
This split has not been run on real assets or Apple Silicon.

The runner only accepts a separate prepared draft in the existing private input
repository with one fixed-name attachment. It requires the draft ID and
archive SHA-256 from the protected environment, rejects the raw draft ID,
bounds download and extraction, and checks the 60 GiB floor again after
staging. The archive and each delivery asset are limited to less than 2 GiB.
Actual compressed size, unpacked size, Xcode/Metal duration and delivery time
have not been measured with real inputs.

Two installation tokens are scoped to the existing private repositories.
`TOTK_INPUT_INSTALLATION_TOKEN` has Contents read on the input repository.
`TOTK_DELIVERY_INSTALLATION_TOKEN` has Contents read/write on the output
repository. The workflow checks exact repository IDs, private visibility, and
the claimed expiry window before use. The input token is only in the input
step, and the delivery token is only in the delivery step. GitHub grants
Contents at repository scope, so the input token is technically capable of
accessing other eligible contents of that repository. The adapter checks the
explicit prepared draft and never requests the raw draft. Read-only
installation access to a private draft and its attachment still needs live
verification. Keep the signing keys outside the runner. Allow at least
52 minutes of validity for the 50-minute job when it starts.

Once the existing IPA validator succeeds, the delivery adapter uploads the
unsigned IPA, separate shader seed, and checksums to a run-specific draft in
the private build repository. If upload fails, it attempts to delete only
that draft. A failed rollback or cancellation can leave a private incomplete
draft for the owner to inspect. There is no public Actions artifact or cache,
and network responses, signed redirects, credentials and build logs are
suppressed. The final cleanup removes the temporary work directory.

Run the route-only fixture tests locally with
`python3 -m unittest discover -s tests -p test_totk_ios_private_route.py -v`.
They use fake files and mocked network calls with no GitHub Actions run.
