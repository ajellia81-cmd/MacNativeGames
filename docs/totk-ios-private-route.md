# TOTK 1.4.3 private preparation and delivery

The draft workflow remains disabled behind the protected main ref, the
`totk-ios-manual` approval environment and the unset `TOTK_PRIVATE_ROUTE_READY`
variable. The public macOS job only performs device compilation, Metal
compilation and packaging. It does not run the private producer.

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

The producer calls the pinned `build_app.py` stages in order. The stages identify
the base and the update, verify the update ExeFS and rewrite ARM64 modules,
verify fonts and merge the 1.4.3 RomFS with IVFC and expected hash checks, build
overlays and the startup shader seed, then build the runtime and run its native
`export-ios` command. It authenticates the approved icon and writes the export
manifest and the archive SHA-256. The producer retains the verified full RomFS
on its private volume for separate device data preparation.

Draft PR #2 adds a Linux split-archive and native BKTR path in
`games/totk/scripts/extract_update_romfs.py`. It can generate a verified index
and selected assets without writing the full image. The pinned seed and overlay
consumers still seek into the full RomFS and the native export requires Darwin
ARM64. PR #2 therefore cannot replace the private producer itself. This producer
requires a seekable base XCI beforehand and does not assume the raw GitHub draft
is already materialized. There is no verified private Apple Silicon host for
that producer under the current constraints.

## Public runner input and private output

The staged archive contains just the versioned rewritten/fixup files, exported
text segments, authenticated export manifest, runtime tables and metadata,
RomFS indexes, overlays, startup shader sources and reflection, shared fonts,
and the approved icon and display name. Raw XCI/NSP/NCA files, 7z volumes,
firmware NCAs, keys, ExeFS, host executables, logs and the complete RomFS are
excluded. The app expects its runtime RomFS to be supplied separately in
`Documents/GameData`. Native libraries compiled solely from the pinned public
tree are prepared in a token-free step.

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
