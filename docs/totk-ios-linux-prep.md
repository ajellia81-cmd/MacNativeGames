# Verified Linux inputs for the TOTK iOS preparation route

Generate the exact RomFS paths requested by both overlay consumers:

```sh
python3 games/totk/scripts/make_romfs_patches.py --version v143 --print-selection > capture.json
python3 games/totk/scripts/make_output_res_overlay.py --version v143 --print-selection > heap.json
python3 -c 'import json; print(json.dumps(sorted(set(json.load(open("capture.json")) + json.load(open("heap.json"))))))' > overlay-selection.json
```

Pass the combined file as `--stream-selection` to the existing BKTR split
input command. Optionally pass `--shader-selection games/totk/assets/shader_list.tsv`
to also retain every shader candidate and shader-list locator source. The
extractor scans raw file ranges with the same prefixes and embedded marker
as the ordinary inventory. It still reads and authenticates the complete
stream. Candidate matching uses one bounded block and a seven-byte carry
between blocks belonging to the same file. It keeps the order of discovery
the same downstream by presenting retained files in the same sorted order.
The index binds the selection to the shader list and records the retained
byte count. The extractor checks available space before writing any retained
files. It rejects an unverified stream or an overlapping range layout.

Point each overlay command's `--romfs` argument at the verified directory.
The same directory is accepted by `prepare_shader_seed.py --romfs` when the
shader selection was generated with the same shader list. The seed builder
verifies each retained file before decoding it and uses the original
inventory and translation code. The full-image path remains available.
The native runtime index can be generated from the verified index alone.

This path does not write `romfs.bin`. It must still have room for all retained
files and subsequent shader outputs. Compressed packages are retained when
their header matches, even when they eventually contain no shaders. The
actual retained size and time are unknown until measured with an authorized
input. The private release input described below can supply the split volumes.
The separate complete runtime RomFS for the phone remains to be prepared.

## Linux shader translation

Build the pinned vendored service with a local .NET 10 SDK and the pinned
SPIRV-Cross sources with a C++ compiler:

```sh
python3 games/totk/tools/totk_xlate/publish_linux.py "$LINUX_TOOLS" --dotnet "$DOTNET"
```

The tool runs a synthetic compute-shader smoke test before publishing its
local tool directory. Use its `totk_xlate` and `spirv-cross` as the two inputs
to `prepare_shader_seed.py`. The managed service and supported process-mode
SPIRV-Cross invocation are used for off-device preparation. The iOS target
still links its existing NativeAOT implementation. The outputs here are
Metal source and reflection. Apple Metal compilation and iOS linking stay
in the protected macOS draft workflow.

## Produce the existing private bundle layout

Set the extractor's output to `$PRIVATE_WORK/source-work/totk/extracted/v143/romfs`.
Its verified directory stays in place while the Linux preparation command
creates the rewritten modules, verified fonts, overlays, tables and shaders
around it. The command needs Python 3.14, rsync, the locally built shader tools
and separately approved local access to the 1.4.3 update, keys and unpacked
firmware. It has no authenticated remote input or upload operation.

```sh
python3.14 tools/prepare_totk_ios_linux.py --work "$PRIVATE_WORK" \
  --update "$UPDATE_NSP" --keys "$KEY_FILE" --firmware "$FIRMWARE_DIR" \
  --tools "$LINUX_TOOLS"
```

The finished work tree is the input to the `pack` command in PR #1. Its
allowlist excludes the retained source assets, logs, firmware and keys.

## Probe the existing release route

The separate `tools/probe_totk_release_range.py` requires the existing
input reader app's one-repository installation token, supplied to the
private Linux process as `TOTK_INPUT_INSTALLATION_TOKEN` by the approved
issuer. Supply the approved identifiers locally as `TOTK_INPUT_REPOSITORY`
and `TOTK_INPUT_RELEASE_ID`. It checks the draft attachment metadata, then requests only bytes
0 through 31 of its first split volume. The probe requires HTTP 206,
the exact Content-Range, and a strong ETag through the runtime reader's
same response validator. If the server offers a full response, the probe
closes it without reading its body. The byte contents, token, attachment
names and signed redirect are never printed or saved. It cannot run in
GitHub Actions and does not accept keys or write a download.

## Read split volumes in a private Linux job

The draft transport accepts `--base-7z-release-manifest` with `-` in place of
the local first volume. It also requires the original member name and size,
the pinned whole merged RomFS size and SHA-256, and a stream selection.
The local manifest records `repository`, `release_id`, and `volumes` (ordered
objects with `name`, integer `id`, integer `size`, and `sha256`).
It is kept in the private work directory. The update NSP remains a separate
local input. Provide the scoped app installation token only through the
approved private environment. The command removes that environment variable
before starting the native child. GitHub Actions is rejected for this route.

The reader matches all nine volumes against the private release metadata,
requests at most 4 MiB per fetch, and retains one compressed block in RAM.
It requires matching range boundaries and a stable strong ETag, and closes
a full-file response without reading its body. It sends the token only to
the GitHub API. A cached signed link can be refreshed once on a rejection,
with the original ETag enforced on the replacement response. The full
RomFS stream is still checked against its independently pinned size and
digest before the index and selected files are published. The SHA-256
values in the release metadata bind asset identities. The reader does
not re-hash every byte of the compressed volumes.

An offline fixture exercised this input through libarchive, the native
socket bridge and the selection CLI, with zero locally downloaded volumes.
Real range responses, validator availability, transfer time and disk
headroom for the real selected files have yet to be measured.

Each streamed merge pass and the aggregate run report elapsed seconds,
requested compressed blocks, accepted compressed bytes, cache hits,
decoded bytes and decoder restarts. These counters go to standard error
so the result JSON stays stable. They exclude metadata and HTTP headers.
They reveal repeated decoding and transport on distant backward seeks
without printing attachment names, signed URLs, tokens or file contents.
Measure the real totals before deciding whether the job fits the existing
one-hour credential window.
