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

PR #2 adds a private Linux preparation path. The BKTR reader produces the
verified index and retains the files needed for both overlays and shader
discovery. The shader consumer can translate this selection into startup
Metal sources through the host-only Linux translator. The commands and work
tree layout are in [the Linux preparation draft](https://github.com/ajellia81-cmd/MacNativeGames/pull/2).
The Linux path has passed an end-to-end synthetic shader test. Access to the
actual split volumes under the private disk limit, retained asset size,
and the complete v1.4.3 production run remain unverified.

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
repository. It accepts either the fixed-name prepared archive or a contiguous
set of numbered private parts. It requires the draft ID and whole archive
SHA-256 from the protected environment and rejects the raw draft ID.

### Public disk budget

GitHub lists 14 GB SSD for its standard public macOS ARM64 runner. This is the
hardware specification. Each check below measures available bytes on the live
work volume with that phase's existing files in place. The private producer's
60 GiB rule is still applied to the raw-data path.

| Phase | Maximum simultaneous working set accounted for |
| --- | --- |
| Download and expand | Public tools, verified gzip and allocation-rounded extracted files. The gzip is removed synchronously before export. Extraction checks the exact allowed tar inventory before writing. |
| Export | Staged tree plus rewritten-module bytes and up to two Apple page round-ups per module for its two export sections, including file and manifest allocation. |
| Metal | Staged tree and exports, plus one rounded shader-source copy and the reviewed compiler scratch byte ceiling. Scratch covers AIR, metallibs, cache aliases/copies and temporary files. The compiler cache is removed at completion. |
| Xcode link | The resident compiled seed and staged data, one extra compiled seed copy, one game-resource copy and the reviewed Xcode scratch byte ceiling. The ceiling covers dependency builds, generated files, logs, DerivedData, the linked product and its app copy. APFS clone savings are excluded from the reservations. |
| IPA package | Verified app and external compiled seed plus the store-only IPA bound, including ZIP directory and entry overhead. The Mach-O is checked in the app in place. The build tree, caches and exports are removed before packaging, and the app is removed after ZIP integrity verification. |
| Shader archive and delivery | The IPA, external seed and bounded gzip output. The expanded seed is removed before private delivery. Upload does not create another file copy. |

The guard keeps a 512 MiB start reserve above each computed requirement.
The export, Metal and Xcode subprocesses sample volume free bytes every
250 ms, stop their process group if growth exceeds the phase reservation
or free bytes fall below the emergency 256 MiB floor, and report only byte
counts and phase names. Sampling is not a kernel quota. Use reviewed byte
ceilings for the unbounded tool outputs in the protected environment
(`TOTK_PUBLIC_METAL_BYTES` and `TOTK_PUBLIC_XCODE_BYTES`). The draft fails
before reading the private bundle if these ceilings are unset. There are no
default estimates for either compiler. The new thresholds have fixture
coverage only, with no actual build or runner capacity measurement.

### Release attachment size

Each release attachment stays strictly below 2 GiB. The default private
producer writes one gzip and stops at the attachment limit. If it needs
multiple assets, use the offline producer's explicit multipart mode:

```sh
bash scripts/totk-ios-private-route.sh pack "$PRIVATE_WORK" --multipart \
  --icon "$APPROVED_ICNS" --output "$PRIVATE_OUTPUT/totk-v143-prepared-parts"
```

This writes up to nine one-GiB parts directly from a single gzip stream, with
a possibly shorter final part, and prints the combined SHA-256. Publish only
the numbered files together in the same approved private **prepared** draft.
Do not mix an original package or a single prepared gzip into that draft.
Use the combined digest in the protected `TOTK_PREPARED_SHA256` setting.

The receiving route checks the contiguous names, sizes and GitHub's SHA-256
metadata for every part. It reserves the total compressed size first and
appends each verified transfer to one local temporary archive. It checks the
combined SHA-256 before inspecting the tar. A rejected part or archive is
removed before any extraction. The peak staging estimate still includes
the combined gzip and the expanded tree. This mode does not lower the
Metal or Xcode requirements.

The first IPA and external shader gzip each still use one private attachment.
If either exceeds its single-asset limit, the route stops before creating an
output draft. A split IPA would require a verified reassembly path before
sideloading. Actual attachment sizes and whether multipart input is needed
remain unmeasured.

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
