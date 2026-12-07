"""Move only the reviewed first-build inputs and outputs between private releases."""

import argparse
from contextlib import nullcontext
import hashlib
import http.client
import json
import os
import plistlib
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from urllib.parse import urlencode, urlsplit

PIN = "895a024da76ed337fbc6799fb56478c24c90ee08"
NATIVE_PORT_PATCH_SHA256 = "4d8b7cf9f51cd06ca0c71edd43b07e7531b8a933ab6029f02750e89e63929256"
OWNER = "ajellia81-cmd"
INPUT = f"{OWNER}/totk-ios-private-inputs"
OUTPUT = f"{OWNER}/totk-ios-private-build"
RAW_RELEASE = 467314777
ASSET = "totk-v143-prepared.tar.gz"
METAL_ASSET = "TOTK-shader-seed.tar.gz"
METAL_PROVENANCE = "metal-build-provenance.json"
DISPLAY_NAME = "젤다의 전설 티어스 오브 더 킹덤"
ICON_SHA = "45130d5b99b50f53e63a22702ad8b86364850c6e067c9bc7db9743b88e0fcbc2"
ASSET_LIMIT = 2 * 1024**3
EXPANDED_LIMIT = 8 * 1024**3
PART_BYTES = 1024**3
MAX_PARTS = 9
COMPRESSED_LIMIT = PART_BYTES * MAX_PARTS
PARTS_DIRECTORY = "totk-v143-prepared-parts"
PRIVATE_MIN_FREE = 60 * 1024**3
MIB = 1024**2
START_RESERVE = 512 * MIB
STOP_RESERVE = 256 * MIB
PAGE = 16 * 1024
CHUNK = 1024**2
API = "api.github.com"
UPLOADS = "uploads.github.com"
CDN = {"release-assets.githubusercontent.com", "objects.githubusercontent.com", "github-cloud.s3.amazonaws.com"}
DATA = "tree/build/game-data/v143/"
SEED = "tree/build/shader-seed/v143/"
ROMFS = "tree/extracted/v143/romfs/"
PATCH = "tree/extracted/v143/romfs-patches"
NATIVE_SIZE = "2868x1320"
NATIVE_HEAP_OVERLAY = f"{PATCH}-out/{NATIVE_SIZE}-scene-{NATIVE_SIZE}"
NATIVE_HEAPDEF = "System/HeapSize/Product.Nin_NX_NVN.HeapDef.byml.zs"
FONTS = "tree/extracted/firmware/shared-fonts/"
REWRITTEN = "tree/rewritten/v143/"
EXPORTS = "exported-text/"
ICON = "tree/build/AppIcon.icns"
TABLES = ("runtime-tables.bin", "rewriter.txt", "process.txt", "romfs-config.txt", "shared-fonts.txt")
SEED_METADATA = ("seed-manifest.json", "pso_manifest.tsv", "shader-keys.json")
REQUIRED = {
    ICON, "display-name",
    ROMFS + "index.json", ROMFS + "runtime-index.bin", FONTS + "manifest.json",
    PATCH + "/manifest.tsv", *(DATA + name for name in TABLES),
    *(SEED + name for name in SEED_METADATA),
}
MODULE = r"(?:main|sdk|subsdk[0-9])"
SAFE_PART = re.compile(r"[A-Za-z0-9_.+ -]+")
HEX = re.compile(r"[0-9a-f]{64}")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def allowed(name):
    parts = name.split("/")
    if any(not SAFE_PART.fullmatch(part) or part in (".", "..") for part in parts):
        return False
    if name in REQUIRED:
        return True
    if any(part.lower().startswith("romfs.bin") or part.lower().endswith(
        (".keys", ".pem", ".xci", ".xcz", ".nsp", ".nsz", ".nca", ".ncz", ".tik", ".7z", ".ipa")
    ) for part in parts):
        return False
    if re.fullmatch(REWRITTEN + MODULE + r"\.(?:patched\.bin|fixups\.tsv)", name):
        return True
    if re.fullmatch(SEED + r"[^/]+(?:_b\.metal|_b\.json|\.variants)", name):
        return True
    if re.fullmatch(FONTS + r"[^/]+\.bfttf", name):
        return True
    # Overlays are packaged as runtime resources. Limit to the formats generated
    # by the pinned overlay scripts instead of copying whole extracted folders.
    return name.startswith((PATCH + "/", PATCH + "-out/")) and name.endswith(
        ("/manifest.tsv", "/overlay.json", ".zs", ".pack", ".bfarc", ".blarc", ".bgyml", ".byml")
    )


def location(work, name):
    if name.startswith("tree/"):
        return work / "source-work" / "totk" / name.removeprefix("tree/")
    return work / name


def verify_staged(work, names):
    require(REQUIRED <= names, "incomplete prepared input set")
    require(sum(n.endswith(".bfttf") for n in names) == 6, "expected six verified shared fonts")
    require(any(n.startswith(SEED) and n.endswith("_b.metal") for n in names), "missing shader sources")
    require({f"{NATIVE_HEAP_OVERLAY}/{file}" for file in ("manifest.tsv", "overlay.json", NATIVE_HEAPDEF)} <= names,
            "missing 2868x1320 canvas and scene heap overlay")
    overlay = json.loads(location(work, NATIVE_HEAP_OVERLAY + "/overlay.json").read_text(encoding="utf-8"))
    require(overlay.get("version") == "v143" and overlay.get("size") == NATIVE_SIZE
            and overlay.get("scene") == NATIVE_SIZE and overlay.get("extra_kib") == 446464,
            "wrong native canvas and scene heap budget")
    require(location(work, "display-name").read_text(encoding="utf-8").rstrip("\n") == DISPLAY_NAME, "wrong display name")
    require(sha(location(work, ICON)) == ICON_SHA, "wrong approved icon digest")
    names_by_suffix = [
        {name.removeprefix(REWRITTEN).removesuffix(suffix) for name in names
         if name.startswith(REWRITTEN) and name.endswith(suffix)}
        for suffix in (".patched.bin", ".fixups.tsv")
    ]
    require({"main", "sdk"} <= names_by_suffix[0] == names_by_suffix[1], "incomplete rewritten module pairs")


class SpaceError(ValueError):
    """A diagnostic containing only a phase label and byte counts."""


def require_space(work, phase, additional, *, report=False):
    need = additional + START_RESERVE
    free = shutil.disk_usage(work).free
    if free < need:
        raise SpaceError(f"{phase}: requires {need} available bytes, measured {free}")
    if report:
        print(f"{phase}: required {need}, available {free} bytes", flush=True)


def allocated(size, block):
    # Round data allocation up and reserve a metadata block per entry.
    return ((size + block - 1) // block + 1) * block


def allocation_unit(work):
    return max(4096, os.statvfs(work).f_frsize)


def bounded_files(root):
    require(root.is_dir() and not root.is_symlink(), "missing regular output directory")
    for path in sorted(root.rglob("*")):
        file_type = path.lstat().st_mode
        require(stat.S_ISREG(file_type) or stat.S_ISDIR(file_type), "unsafe output member")
        yield path


def copy_space(root, work):
    block = allocation_unit(work)
    return block + sum(allocated(path.stat().st_size if path.is_file() else 0, block)
                       for path in bounded_files(root))


def public_budgets():
    values = {}
    for stage in ("METAL", "XCODE"):
        raw = os.environ.get(f"TOTK_PUBLIC_{stage}_BYTES", "")
        if not re.fullmatch(r"[1-9][0-9]{0,13}", raw):
            raise SpaceError(f"{stage}: missing reviewed public-work byte ceiling")
        values[stage] = int(raw)
    return values


def terminate_guarded_process(signum, _frame):
    raise SystemExit(128 + signum)


def guarded_run(command, work, phase, budget, *, cwd, env, log, metal_progress=False):
    previous_sigterm = signal.signal(signal.SIGTERM, terminate_guarded_process)
    try:
        run_with_disk_guard(command, work, phase, budget, cwd=cwd, env=env, log=log,
                            metal_progress=metal_progress)
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)


def run_with_disk_guard(command, work, phase, budget, *, cwd, env, log, metal_progress):
    require_space(work, phase, budget, report=True)
    before = shutil.disk_usage(work).free
    # Preserve headroom if unrelated disk users or the compiler consume more
    # than expected. This is a sampling guard, not a filesystem quota.
    stop_at = max(STOP_RESERVE, before - budget)
    lowest = before
    next_progress = 1000
    with log.open("xb") as stream, log.open("rb") as progress:
        with subprocess.Popen(command, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT,
                              start_new_session=True) as child:
            try:
                while True:
                    lowest = min(lowest, shutil.disk_usage(work).free)
                    if lowest < stop_at:
                        raise SpaceError(f"{phase}: exceeded the byte ceiling or free-space floor")
                    try:
                        result = child.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        if metal_progress:
                            for line in iter(lambda: progress.readline(4096), b""):
                                match = re.fullmatch(rb"compiled ([0-9]{1,6})/([0-9]{1,6}) iOS metallibs\n", line)
                                if match is None:
                                    continue
                                done, total = map(int, match.groups())
                                if next_progress <= done <= total:
                                    print(f"Metal progress: {done}/{total} metallibs", flush=True)
                                    next_progress = (done // 1000 + 1) * 1000
                        continue
                    lowest = min(lowest, shutil.disk_usage(work).free)
                    if lowest < stop_at:
                        raise SpaceError(f"{phase}: exceeded the byte ceiling or free-space floor")
                    if result:
                        raise subprocess.CalledProcessError(result, command)
                    print(f"{phase}: sampled additional peak {before - lowest} bytes", flush=True)
                    return
            except BaseException:
                if child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                raise


def archive_items(source):
    names = set()
    total = 0
    for member in source:
        name = member.name
        require(member.type == tarfile.REGTYPE and not member.sparse and allowed(name), "blocked archive member")
        require(name not in names and len(names) < 250_000, "duplicate or excessive archive members")
        require(0 <= member.size < ASSET_LIMIT, "invalid prepared member size")
        total += member.size
        require(total <= EXPANDED_LIMIT, "prepared archive is too large")
        names.add(name)
        yield member


def unpack(archive, work):
    block = allocation_unit(work)
    with tarfile.open(archive, "r|gz") as source:
        sizes = {member.name: member.size for member in archive_items(source)}
    directories = {parent for name in sizes for parent in location(work, name).parents
                   if parent.is_relative_to(work) and not parent.exists()}
    expansion = len(directories) * block + sum(allocated(size, block) for size in sizes.values())
    require_space(work, "Archive expansion alongside the verified download", expansion, report=True)
    with tarfile.open(archive, "r|gz") as source:
        for member in archive_items(source):
            target = location(work, member.name)
            require(target.resolve().is_relative_to(work.resolve()), "unsafe staging target")
            target.parent.mkdir(parents=True, exist_ok=True)
            require_space(work, "Archive member write", allocated(member.size, block))
            with source.extractfile(member) as entry, target.open("xb") as output:
                shutil.copyfileobj(entry, output, CHUNK)
    verify_staged(work, sizes.keys())


def export_space(work):
    # Each module emits text and patch sections of its verified file, plus
    # two Apple-page round-ups. Account for the files and the manifest.
    block = allocation_unit(work)
    modules = list(location(work, REWRITTEN).glob("*.patched.bin"))
    return 3 * block + sum(allocated(module.stat().st_size + 2 * PAGE, block) + 2 * block
                           for module in modules)



def connection(host, method, endpoint, headers, body=None):
    conn = http.client.HTTPSConnection(host, timeout=45)
    try:
        conn.request(method, endpoint, body=body, headers=headers)
        return conn, conn.getresponse()
    except BaseException:
        conn.close()
        raise


def headers(token, accept="application/vnd.github+json"):
    return {
        "Authorization": f"Bearer {token}", "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "totk-first-ipa",
    }


def api(token, method, endpoint, status, payload=None):
    request_headers = headers(token)
    body = None
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    conn, response = connection(API, method, endpoint, request_headers, body)
    try:
        require(response.status == status, "private GitHub API request failed")
        if status == 204:
            return None
        data = response.read(4 * CHUNK + 1)
        require(len(data) <= 4 * CHUNK, "GitHub response too large")
        return json.loads(data)
    finally:
        conn.close()


def verify_repository(token, repo, expected_id):
    record = api(token, "GET", f"/repos/{repo}", 200)
    require((record.get("full_name"), record.get("id"), record.get("private")) == (repo, expected_id, True),
            "unexpected destination repository")


def download_into(token, asset, expected_size, expected_digest, open_output):
    conn, response = connection(API, "GET", f"/repos/{INPUT}/releases/assets/{asset}",
                                headers(token, "application/octet-stream"))
    try:
        if response.status == 302:
            redirect = urlsplit(response.getheader("Location", ""))
            require(redirect.scheme == "https" and redirect.netloc in CDN and redirect.path.startswith("/")
                    and not redirect.fragment, "unexpected GitHub download redirect")
            conn.close()
            path = redirect.path + ("?" + redirect.query if redirect.query else "")
            conn, response = connection(redirect.netloc, "GET", path, {"User-Agent": "totk-first-ipa"})
        require(response.status == 200, "release asset download failed")
        digest = hashlib.sha256()
        received = 0
        with open_output() as target:
            while block := response.read(CHUNK):
                received += len(block)
                require(received <= expected_size, "release asset exceeds declared size")
                target.write(block)
                digest.update(block)
        require(received == expected_size and digest.hexdigest() == expected_digest, "release asset digest or size mismatch")
    finally:
        conn.close()


def download(token, asset, expected_size, expected_digest, output):
    download_into(token, asset, expected_size, expected_digest, lambda: output.open("xb"))


def part_name(number):
    return f"{ASSET}.part{number:02d}"


def prepared_assets(assets):
    require(isinstance(assets, list) and 0 < len(assets) <= MAX_PARTS and
            all(isinstance(asset, dict) for asset in assets), "invalid prepared release attachment count")
    names = [asset.get("name") for asset in assets]
    require(all(isinstance(name, str) for name in names), "invalid prepared asset name")
    ordered = sorted(assets, key=lambda asset: asset["name"])
    single = names == [ASSET]
    require(single or [asset["name"] for asset in ordered] == [part_name(i) for i in range(1, len(ordered) + 1)],
            "expected one prepared bundle or a contiguous set of private parts")
    asset_ids = set()
    total = 0
    for index, asset in enumerate(ordered):
        asset_id, size = asset.get("id"), asset.get("size")
        require(type(asset_id) is int and asset_id > 0 and asset_id not in asset_ids and
                asset.get("state") == "uploaded", "invalid prepared asset identity")
        require(type(size) is int and 0 < size < ASSET_LIMIT, "invalid prepared asset size")
        if not single:
            require(size <= PART_BYTES and (index == len(ordered) - 1 or size == PART_BYTES),
                    "invalid prepared part size")
            part_digest = asset.get("digest")
            require(isinstance(part_digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", part_digest),
                    "missing private part digest")
        total += size
        asset_ids.add(asset_id)
    require(total <= COMPRESSED_LIMIT, "prepared compressed archive is too large")
    return ordered, total


def download_prepared(token, assets, digest, archive):
    if assets[0]["name"] == ASSET:
        asset = assets[0]
        download(token, asset["id"], asset["size"], digest, archive)
        return
    # Verify each release asset while appending directly to the sole local
    # archive. The trusted combined digest is checked before reading any tar.
    with archive.open("xb") as target:
        for asset in assets:
            download_into(token, asset["id"], asset["size"], asset["digest"].removeprefix("sha256:"),
                          lambda: nullcontext(target))
    require(sha(archive) == digest, "reconstructed prepared archive digest mismatch")


def prepare(work, token, repo_id, release_id, digest, *, published_tag=None, metal_digest=None):
    require(HEX.fullmatch(digest), "expected a pinned prepared archive digest")
    if release_id is not None:
        require(type(release_id) is int and release_id > 0 and release_id != RAW_RELEASE,
                "expected a pinned prepared release")
    if published_tag is None:
        require(release_id is not None, "expected a pinned prepared release")
    else:
        require(re.fullmatch(r"totk-ios-v143-prepared-[A-Za-z0-9][A-Za-z0-9.-]{0,48}", published_tag),
                "expected a pinned prepared release tag")
    require_space(work, "Before reading the prepared attachment metadata", 0)
    verify_repository(token, INPUT, repo_id)
    releases = f"/repos/{INPUT}/releases"
    if published_tag is None:
        release = api(token, "GET", f"{releases}/{release_id}", 200)
        require(release.get("id") == release_id and release.get("draft") is True,
                "expected a separate prepared draft")
    else:
        release = api(token, "GET", f"{releases}/tags/{published_tag}", 200)
        resolved_id = release.get("id")
        require(
            type(resolved_id) is int and resolved_id > 0 and resolved_id != RAW_RELEASE and
            release_id in (None, resolved_id) and release.get("tag_name") == published_tag and
            release.get("draft") is False and release.get("prerelease") is True and
            isinstance(release.get("published_at"), str) and bool(release["published_at"]),
            "expected the dedicated prepared prerelease in the verified private repository",
        )
        release_id = resolved_id
    assets = api(token, "GET", f"{releases}/{release_id}/assets?per_page={MAX_PARTS + 2}", 200)
    metal_asset = None
    if metal_digest is not None:
        require(published_tag is not None and HEX.fullmatch(metal_digest), "expected a pinned private Metal archive")
        require(isinstance(assets, list) and all(isinstance(asset, dict) for asset in assets),
                "invalid private attachment list")
        matches = [asset for asset in assets if asset.get("name") == METAL_ASSET]
        require(len(matches) == 1, "expected one private Metal archive attachment")
        metal_asset = matches[0]
        assets = [asset for asset in assets if asset is not metal_asset]
    assets, total = prepared_assets(assets)
    if published_tag is not None and len(assets) == 1 and assets[0]["name"] == ASSET:
        require(assets[0].get("digest") == f"sha256:{digest}", "prepared archive metadata digest mismatch")
    archive = work / ASSET
    require_space(work, "Prepared archive download", allocated(total, allocation_unit(work)), report=True)
    try:
        download_prepared(token, assets, digest, archive)
        unpack(archive, work)
    finally:
        archive.unlink(missing_ok=True)
    (work / "prepared-input.sha256").write_text(digest + "\n", encoding="ascii")
    if metal_asset is not None:
        asset_id, size = metal_asset.get("id"), metal_asset.get("size")
        require(type(asset_id) is int and asset_id > 0 and asset_id not in {asset["id"] for asset in assets}
                and type(size) is int and 0 < size < ASSET_LIMIT and metal_asset.get("state") == "uploaded"
                and metal_asset.get("digest") == f"sha256:{metal_digest}", "invalid private Metal archive metadata")
        require_space(work, "Private Metal archive download", allocated(size, allocation_unit(work)), report=True)
        download(token, asset_id, size, metal_digest, work / METAL_ASSET)
    require_space(work, "After removing the prepared archive", export_space(work), report=True)


def upstream(port):
    head = subprocess.check_output(["git", "-C", port, "rev-parse", "HEAD"], text=True).strip()
    require(head == PIN, "wrong public source commit")
    patch = Path(__file__).resolve().with_name("totk-ios-native-docked.patch")
    require(sha(patch) == NATIVE_PORT_PATCH_SHA256, "wrong reviewed native iOS patch")
    git = ["git", "-C", port]
    require(not subprocess.check_output([*git, "status", "--porcelain"]), "public checkout must be clean")
    subprocess.run([*git, "apply", "--check", patch], check=True)
    subprocess.run([*git, "apply", patch], check=True)
    sys.path.insert(0, str(port))
    import build_app
    return build_app


def setup(work, port):
    limits = public_budgets()
    require(work.stat().st_dev == port.stat().st_dev, "expected a single measured public build volume")
    require_space(work, "Public tool preparation", 0, report=True)
    temp = work / "tmp"
    temp.mkdir()
    # Keep every temporary path controlled by this workflow on the measured
    # volume and out of shared tool caches.
    os.environ["TMPDIR"] = str(temp)
    src = upstream(port)
    logs = work / "logs"
    logs.mkdir(exist_ok=True)
    os.environ["MNG_DEPS_CACHE"] = str(work / "deps-cache")
    tree = src.prepare_work(work / "source-work", Path(sys.executable), logs)
    with src.deps.locked():
        tools = src.deps.build_tools(("meson", "ninja", "cmake"))
    src.build_device_translator(tree, logs)
    src.codec_libraries("macos")
    # This target links a host from the pinned public source only. The
    # runtime-v143 target would also try to build tables from player data.
    src.run(["make", f"-j{os.cpu_count() or 4}", "build/totk-native-v143"],
            logs / "export-host.log", cwd=tree, env=os.environ.copy())
    (work / "tools-path").write_text(str(tools) + "\n")
    require_space(work, "After public tool preparation", max(limits.values()), report=True)
    (work / "public-workspace-ready").touch(exist_ok=False)


def asset_size(path):
    require(path.is_file() and not path.is_symlink(), "missing approved output file")
    size = path.stat().st_size
    require(0 < size < ASSET_LIMIT, "output exceeds GitHub release asset limit")
    return size


def upload(token, release_id, path):
    endpoint = f"/repos/{OUTPUT}/releases/{release_id}/assets?" + urlencode({"name": path.name})
    size = asset_size(path)
    request_headers = dict(headers(token), **{"Content-Type": "application/octet-stream", "Content-Length": str(size)})
    with path.open("rb") as body:
        conn, response = connection(UPLOADS, "POST", endpoint, request_headers, body)
        try:
            require(response.status == 201, "private release upload failed")
            raw = response.read(CHUNK + 1)
            require(len(raw) <= CHUNK, "upload response too large")
            record = json.loads(raw)
            require((record.get("name"), record.get("size"), record.get("state")) == (path.name, size, "uploaded"),
                    "private release upload was not confirmed")
        finally:
            conn.close()


def deliver(work, token, repo_id, run_id):
    require(re.fullmatch(r"[1-9][0-9]*", run_id), "invalid run ID")
    require((work / "ipa-verified").is_file(), "unsigned IPA verification did not complete")
    verify_repository(token, OUTPUT, repo_id)
    endpoint = f"/repos/{OUTPUT}/releases"
    output = work / "output"
    ipa = output / "TOTK.ipa"
    seed = output / "TOTK-shader-seed.tar.gz"
    checksums = output / "SHA256SUMS.txt"
    checksums.write_text("".join(f"{sha(file)}  {file.name}\n" for file in (ipa, seed)), encoding="ascii")
    for file in (ipa, seed, checksums):
        asset_size(file)
    tag = f"totk-ios-v143-run-{run_id}"
    release = api(token, "POST", endpoint, 201, {"tag_name": tag, "name": tag, "draft": True})
    release_id = release.get("id")
    require(type(release_id) is int and release_id > 0 and release.get("draft") is True, "private draft creation unconfirmed")
    try:
        for file in (ipa, seed, checksums):
            upload(token, release_id, file)
    except Exception:
        api(token, "DELETE", f"{endpoint}/{release_id}", 204)
        raise


def make_manifest(work):
    rewritten = location(work, REWRITTEN)
    exports = location(work, EXPORTS)
    modules = ["main", "sdk", *(f"subsdk{i}" for i in range(10) if (rewritten / f"subsdk{i}.patched.bin").is_file())]
    record = {"version": "v143"}
    for base, field, suffixes in (
        (exports, "files", ("x0.bin", "x1.bin")),
        (rewritten, "rewritten", ("patched.bin", "fixups.tsv")),
    ):
        pairs = (f"{module}.{suffix}" for module in modules for suffix in suffixes)
        record[field] = {name: sha(base / name) for name in pairs}
    manifest = exports / "export-manifest.json"
    manifest.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    location(work, "export-manifest.sha256").write_text(sha(manifest) + "\n", encoding="ascii")


def export_ios(work):
    tree = work / "source-work" / "totk"
    host = tree / "build/totk-native-v143"
    rewritten = location(work, REWRITTEN)
    exports = location(work, EXPORTS)
    budget = export_space(work)
    require_space(work, "Device code export", budget)
    exports.mkdir()
    # The loader reads tables and rewritten modules, patches and exports
    # them, then returns before boot or RomFS access. Do not give it tokens,
    # key paths, inherited application overrides or original game archives.
    environment = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR") if name in os.environ}
    environment.update(
        TOTK_GAME_DATA=str(location(work, DATA)),
        TOTK_EXPORT_IOS=str(exports),
        TOTK_OPERATION_MODE="docked",
        TOTK_IOS_NATIVE_DOCKED="1",
        TOTK_OUTPUT_RES=NATIVE_SIZE,
        TOTK_RENDER_RES=NATIVE_SIZE,
        TOTK_FIXED_RES="1",  # The native scene stays at 2868x1320 instead of dropping to a lower tier.
        TMPDIR=str(work / "tmp"),
    )
    guarded_run([host, rewritten, "export-ios"], work, "Device code export", budget,
                cwd=tree, env=environment, log=work / "logs" / "export-ios.log")
    make_manifest(work)


def build_environment(work, port):
    env = os.environ.copy()
    env.update(MNG_REPO=str(port), MNG_DEPS_CACHE=str(work / "deps-cache"), TMPDIR=str(work / "tmp"))
    tools = (work / "tools-path").read_text().strip()
    env["PATH"] = tools + os.pathsep + env["PATH"]
    return env


def metal_provenance(work, compiler, env):
    def tool(*arguments):
        return subprocess.check_output(arguments, env=env, stderr=subprocess.DEVNULL).strip()

    xcrun = ("xcrun", "--sdk", "iphoneos")
    return {
        "schema": 1,
        "game_version": "v143",
        "prepared_sha256": (work / "prepared-input.sha256").read_text(encoding="ascii").strip(),
        "compile_seed_sha256": sha(compiler),
        "xcode": tool("xcodebuild", "-version").decode("utf-8"),
        "sdk": tool(*xcrun, "--show-sdk-version").decode("utf-8"),
        "sdk_build": tool(*xcrun, "--show-sdk-build-version").decode("utf-8"),
        "metal_version": tool(*xcrun, "metal", "--version").decode("utf-8"),
        "metal_tool_sha256": sha(Path(os.fsdecode(tool(*xcrun, "--find", "metal")))),
        "metallib_tool_sha256": sha(Path(os.fsdecode(tool(*xcrun, "--find", "metallib")))),
    }


def comparable_metal_provenance(record):
    # The same Metal cryptex can mount at a different path on each VM.
    # Compare its version and both executable hashes, alongside SDK and recipe.
    version = record.get("metal_version")
    if not isinstance(version, str):
        return record
    return {**record, "metal_version": "\n".join(
        line for line in version.splitlines() if not line.startswith("InstalledDir: ")
    )}


def restore_metal_archive(work, archive, root, source_manifest, provenance):
    """Extract only the expected metallibs from the verified private delivery archive."""
    source_record = json.loads(source_manifest.read_text(encoding="utf-8"))
    source_files = source_record["files"]
    libraries = {name.removesuffix(".metal") + ".metallib" for name in source_files if name.endswith("_b.metal")}
    require(bool(libraries) and all(SAFE_PART.fullmatch(name) for name in libraries), "invalid source shader manifest")
    records = {}
    entries = set()
    library_digests = {}
    total = 0
    block = allocation_unit(work)
    root.mkdir()
    with tarfile.open(archive, "r|gz") as compressed:
        for member in compressed:
            prefix, _, name = member.name.partition("/")
            require(prefix == "TOTK-shader-seed" and SAFE_PART.fullmatch(name) and name not in (".", "..")
                    and member.type == tarfile.REGTYPE and not member.sparse
                    and 0 <= member.size < ASSET_LIMIT and name not in entries and len(entries) < 250_000,
                    "invalid private Metal archive member")
            entries.add(name)
            total += member.size
            require(total <= EXPANDED_LIMIT, "private Metal archive expansion exceeds its limit")
            if name in (METAL_PROVENANCE, "seed-manifest.json", "fingerprint.txt"):
                limit = (64 if name == "seed-manifest.json" else 1) * MIB
                require(member.size <= limit, "private Metal archive metadata exceeds its limit")
                with compressed.extractfile(member) as stream:
                    records[name] = stream.read()
            elif name in libraries:
                require_space(work, "Private Metal library restore", allocated(member.size, block))
                target = root / name
                with compressed.extractfile(member) as stream, target.open("xb") as output:
                    shutil.copyfileobj(stream, output, CHUNK)
                library_digests[name] = sha(target)
    if METAL_PROVENANCE not in records:
        return "archive has no verified compiler provenance"
    cached = json.loads(records[METAL_PROVENANCE])
    require(isinstance(cached, dict), "invalid private Metal provenance")
    if comparable_metal_provenance(cached) != comparable_metal_provenance(provenance):
        if cached.get("prepared_sha256") != provenance["prepared_sha256"]:
            return "prepared input changed"
        return "Metal compiler, SDK or compile recipe changed"
    seed = records.get("seed-manifest.json")
    require(seed is not None, "missing private Metal manifest")
    manifest = json.loads(seed)
    require(manifest.get("ios_source_manifest_sha256") == sha(source_manifest)
            and manifest.get("ios_sdk") == "iphoneos", "wrong source or SDK in private Metal manifest")
    archive_files = manifest.get("files")
    require(library_digests.keys() == libraries and isinstance(archive_files, dict)
            and all(archive_files.get(name) == digest for name, digest in library_digests.items()),
            "incomplete or corrupt private Metal libraries")
    # Runtime packaging adds its own file list. Start the link from the original
    # authenticated source manifest and reconstruct the compiler's record.
    source_record["files"] = source_files | library_digests
    source_record.update(ios_source_manifest_sha256=sha(source_manifest), ios_sdk="iphoneos",
                         ios_metallibs=len(libraries), ios_metal_flags=manifest["ios_metal_flags"])
    (root / "seed-manifest.json").write_text(json.dumps(source_record, indent=2) + "\n", encoding="utf-8")
    fingerprint = records.get("fingerprint.txt", b"").strip().decode("ascii")
    if HEX.fullmatch(fingerprint):
        (work / "cached-seed-fingerprint").write_text(fingerprint, encoding="ascii")
    return None


def compile_metal(work, port):
    tree = work / "source-work" / "totk"
    source = location(work, SEED)
    generated = tree / "ios/Gen/totk/shader-seed"
    compiler = port / "games/totk/ios/tools/compile_seed.py"
    env = build_environment(work, port)
    provenance = metal_provenance(work, compiler, env)
    (work / METAL_PROVENANCE).write_text(json.dumps(provenance, sort_keys=True) + "\n", encoding="utf-8")
    archive = work / METAL_ASSET
    if archive.is_file():
        candidate = work / "metal-restore"
        try:
            reason = restore_metal_archive(work, archive, candidate, source / "seed-manifest.json", provenance)
            if reason is None:
                require_space(work, "Reused Metal seed source copy", copy_space(source, work), report=True)
                shutil.copytree(source, generated)
                for file in candidate.iterdir():
                    file.replace(generated / file.name)
                require_reusable_seed(port, source, generated)
                print("Metal libraries reused from verified private archive.", flush=True)
                return
        finally:
            shutil.rmtree(candidate, ignore_errors=True)
            if not (work / "cached-seed-fingerprint").is_file():
                archive.unlink()
    else:
        reason = "no private Metal archive configured"
    require(os.environ.get("TOTK_ALLOW_COLD_METAL") == "true",
            f"Metal reuse unavailable: {reason}. Cold compile requires an explicit workflow input.")
    print(f"Metal compilation required: {reason}.", flush=True)
    budget = public_budgets()["METAL"]
    require_space(work, "Metal source copy and compiler scratch", copy_space(source, work) + budget, report=True)
    shutil.copytree(source, generated)
    guarded_run([tree / ".venv/bin/python", compiler, generated, "iphoneos"],
                work, "Metal compiler scratch", budget, cwd=tree, env=env,
                log=work / "logs" / "iphoneos-shaders.log", metal_progress=True)
    manifest = generated / "seed-manifest.json"
    record = json.loads(manifest.read_text())
    record.update(ios_source_manifest_sha256=sha(source / "seed-manifest.json"), ios_sdk="iphoneos")
    manifest.write_text(json.dumps(record, indent=2) + "\n")
    # This is a cold runner. The pinned build's seed_reusable sees the
    # compiled seed and compiler flags, so the cache can go before Xcode.
    shutil.rmtree(generated.with_name(generated.name + ".ios-metallibs"), ignore_errors=True)
    require(not generated.with_name(generated.name + ".ios-metallibs").exists(), "Metal cache cleanup failed")


def require_reusable_seed(port, source, generated):
    sys.path.insert(0, str(port / "games/totk/ios/tools"))
    try:
        from build_ipa import seed_reusable
        manifest = source / "seed-manifest.json"
        inputs = json.loads(manifest.read_text())["files"]
        require(seed_reusable(generated, sha(manifest), inputs, "iphoneos"),
                "prepared Metal seed would be rebuilt during the Xcode phase")
    finally:
        sys.path.pop(0)


def report_link_failure(logs):
    """Report fixed stage labels and public source locations, never raw private log text."""
    phases = (
        ("ios-icon.log", "icon preparation"),
        ("iphoneos-dependencies.log", "iOS dependencies"),
        ("xcodegen.log", "project generation"),
        ("xcodebuild-ios.log", "Xcode compile or link"),
        ("ios-entitlements.log", "entitlements or app staging"),
        ("shader-list.log", "shader list or final staging"),
    )
    last = next(((name, phase) for name, phase in reversed(phases) if (logs / name).is_file()), None)
    print(f"iOS build failed during {last[1] if last else 'initial app preparation'}.", file=sys.stderr)
    if last and last[0] == "xcodebuild-ios.log":
        public_sources = {"main.m", "frontend_ios.m", "hle_nvn.c", "nvn_mtl.m",
                          "totk_shader_rt.m", "hud_panel.inc"}
        locations = set()
        with (logs / last[0]).open(errors="replace") as stream:
            for line in stream:
                match = re.match(r"^/[^:\n]*/([A-Za-z0-9_.-]+):([1-9][0-9]{0,6}):([1-9][0-9]{0,4}): (?:fatal )?error:", line)
                if match and match[1] in public_sources:
                    locations.add(match.groups())
                    if len(locations) >= 12:
                        break
        for source, line, column in sorted(locations):
            print(f"Public source diagnostic: {source}:{line}:{column}", file=sys.stderr)


def link_app(work, port):
    tree = work / "source-work" / "totk"
    generated = tree / "ios/Gen/totk/shader-seed"
    require_reusable_seed(port, location(work, SEED), generated)
    output = work / "output"
    output.mkdir()
    exports = location(work, EXPORTS)
    digest = location(work, "export-manifest.sha256").read_text().strip()
    require(HEX.fullmatch(digest), "missing valid export manifest hash")
    for lib in ("libtotk_xlate_bootstrap.o", "libtotk_xlate.a", "libtotk_spirv_cross.a"):
        require((tree / "build/ios-xlate" / lib).is_file(), "missing iOS translator library")
    require(sha(location(work, ICON)) == ICON_SHA, "wrong approved icon digest")
    resources = sum(copy_space(location(work, prefix), work) for prefix in (DATA, ROMFS, PATCH, PATCH + "-out", FONTS))
    budget = (public_budgets()["XCODE"] + copy_space(generated, work) + resources)
    try:
        guarded_run([tree / ".venv/bin/python", port / "games/totk/ios/tools/build_ipa.py",
                     "--tree", tree, "--out", output / "TOTK.app", "--logs", work / "logs",
                     "--version", "v143", "--platform", "ios", "--image-outside", "--device-gpu", "none",
                     "--exported-text", exports, "--exported-text-manifest-sha256", digest,
                     "--app-name", DISPLAY_NAME, "--bundle-id", "org.macnativegames.totk"],
                    work, "Xcode scratch, app resource and compiled seed copies", budget,
                    cwd=tree, env=build_environment(work, port), log=work / "logs" / "public-link.log")
    except subprocess.CalledProcessError:
        report_link_failure(work / "logs")
        raise

    apply_iphone_original_graphics_package(output / "TOTK.app")


def apply_iphone_original_graphics_package(app):
    """Set the display policy and omit ignored graphics rows in this unsigned iPhone package."""
    info_path = app / "Info.plist"
    info = plistlib.loads(info_path.read_bytes())
    info["MNGiPhoneOriginalGraphics"] = True
    info_path.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))

    settings_path = app / "Settings.bundle" / "Root.plist"
    settings = plistlib.loads(settings_path.read_bytes())
    graphics_keys = {"TOTK_PICTURE_PROFILE", "TOTK_METALFX", "TOTK_DOCKED",
                     "TOTK_DOCKED_SCENE", "TOTK_OUTPUT_RES", "TOTK_RENDER_RES", "TOTK_TAA", "TOTK_ASPECT"}
    groups = [[]]
    for row in settings["PreferenceSpecifiers"]:
        if row.get("Type") == "PSGroupSpecifier":
            groups.append([])
        groups[-1].append(row)
    rows = []
    for group in groups:
        retained = [row for row in group if row.get("Key") not in graphics_keys]
        if len(retained) == len(group) or any(row.get("Type") != "PSGroupSpecifier" for row in retained):
            rows.extend(retained)
    settings["PreferenceSpecifiers"] = rows
    settings_path.write_bytes(plistlib.dumps(settings))


def verify_app(app):
    info = plistlib.loads((app / "Info.plist").read_bytes())
    require((info.get("CFBundleDisplayName"), info.get("CFBundleIdentifier"), info.get("CFBundleExecutable")) ==
            (DISPLAY_NAME, "org.macnativegames.totk", "TOTK"), "unexpected app identity")
    executable = app / "TOTK"
    with executable.open("rb") as stream:
        magic, cpu, _, kind = struct.unpack("<4I", stream.read(16))
    require((magic, cpu, kind) == (0xfeedfacf, 0x0100000c, 2), "expected ARM64 Mach-O executable")
    payload = subprocess.check_output(["xcrun", "vtool", "-show-build", executable], text=True)
    require([line.split()[-1] for line in payload.splitlines() if line.strip().startswith("platform ")] ==
            ["IOS"], "expected an iOS device binary")


def zip_entries(app):
    for path in bounded_files(app):
        name = path.relative_to(app)
        require(not any(part.lower().endswith((".keys", ".xci", ".nsp", ".nca")) or
                        part.lower().startswith("romfs.bin") for part in name.parts), "excluded data in IPA")
        yield path, (PurePosixPath("Payload/TOTK.app") / name).as_posix()


def zip_space(entries):
    # Store-only ZIP: no compressed temporary. Include local and central
    # records, filename copies, ZIP64 fields and trailing directory records.
    return 1024 + sum((path.stat().st_size if path.is_file() else 0) +
                      2 * len(name.encode("utf-8")) + 256 for path, name in entries)


def write_ipa(work, app, ipa):
    entries = list(zip_entries(app))
    estimate = zip_space(entries)
    if estimate >= ASSET_LIMIT:
        raise SpaceError("IPA size bound approaches the single-asset limit; review private delivery before building")
    require_space(work, "Staged app plus IPA", allocated(estimate, allocation_unit(work)), report=True)
    with zipfile.ZipFile(ipa, "x", compression=zipfile.ZIP_STORED) as archive:
        for path, name in entries:
            archive.write(path, name)
    asset_size(ipa)
    with zipfile.ZipFile(ipa) as archive:
        require(archive.testzip() is None, "corrupt IPA")
    shutil.rmtree(app)


class LimitedWriter:
    def __init__(self, output, *, overflow="Shader archive exceeds the single-asset limit; review private multipart delivery"):
        self.output = output
        self.overflow = overflow
        self.count = 0

    def write(self, data):
        if self.count + len(data) >= ASSET_LIMIT:
            raise SpaceError(self.overflow)
        written = self.output.write(data)
        self.count += written
        return written


def write_seed_archive(work, seed_root, target):
    files = [file for file in bounded_files(seed_root) if file.is_file()]
    # USTAR has one header and at most 511 bytes of padding per file.
    # This is above the zlib deflate bound and the tar end/record padding.
    tar_bound = 20_480 + sum(((file.stat().st_size + 511) // 512 + 1) * 512 for file in files)
    gzip_bound = tar_bound + (tar_bound >> 10) + 1024
    require_space(work, "IPA plus expanded and archived shader seed",
                  allocated(min(gzip_bound, ASSET_LIMIT), allocation_unit(work)), report=True)
    with target.open("xb") as raw:
        with tarfile.open(fileobj=LimitedWriter(raw), mode="w|gz", format=tarfile.USTAR_FORMAT) as archive:
            for file in files:
                archive.add(file, arcname=file.relative_to(seed_root.parent), recursive=False)
    asset_size(target)
    shutil.rmtree(seed_root)


def package(work):
    require((work / "public-workspace-ready").is_file(), "expected a disposable public workspace")
    output = work / "output"
    app = output / "TOTK.app"
    seed_root = output / "TOTK-shader-seed"
    require(app.is_dir() and not app.is_symlink() and seed_root.is_dir(), "expected app and external shader seed")
    verify_app(app)
    # The app and external seed have independent paths under output. Wait
    # for cleanup to finish before using the actual free-space measurement.
    for directory in ("source-work", "exported-text", "deps-cache", "logs", "tmp"):
        path = work / directory
        if path.exists():
            shutil.rmtree(path)
    write_ipa(work, app, output / "TOTK.ipa")
    cached = work / METAL_ASSET
    fingerprint = work / "cached-seed-fingerprint"
    generated_fingerprint = seed_root / "fingerprint.txt"
    if (cached.is_file() and fingerprint.is_file() and generated_fingerprint.is_file()
            and fingerprint.read_text(encoding="ascii") == generated_fingerprint.read_text(encoding="ascii").strip()):
        asset_size(cached)
        cached.replace(output / METAL_ASSET)
        shutil.rmtree(seed_root)
        print("Unchanged private shader seed archive reused.", flush=True)
    else:
        cached.unlink(missing_ok=True)
        provenance = work / METAL_PROVENANCE
        if provenance.is_file():
            shutil.copyfile(provenance, seed_root / METAL_PROVENANCE)
        write_seed_archive(work, seed_root, output / METAL_ASSET)
    (work / "ipa-verified").touch(exist_ok=False)


def collect(work):
    # Select directories from a fresh producer tree. Ignore excluded material,
    # including any nearby original containers, rather than archiving the tree.
    candidates = set(REQUIRED)
    for prefix in (REWRITTEN, SEED, FONTS, PATCH, PATCH + "-out"):
        for path in location(work, prefix).rglob("*"):
            name = (PurePosixPath(prefix) / path.relative_to(location(work, prefix))).as_posix()
            if allowed(name):
                require(not path.is_symlink(), "unsafe file in producer output")
                if path.is_file():
                    candidates.add(name)
    for name in candidates:
        target = location(work, name)
        require(target.is_file() and target.resolve() == target.absolute(), "missing or indirect producer file")
    return candidates


class PartWriter:
    """Write a single gzip stream straight into numbered release-sized files."""

    def __init__(self, directory):
        self.directory = directory
        self.digest = hashlib.sha256()
        self.number = self.count = self.total = 0
        self.file = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.file is not None:
            self.file.close()

    def write(self, data):
        require(self.total + len(data) <= COMPRESSED_LIMIT, "prepared compressed archive is too large")
        remaining = memoryview(data)
        while remaining:
            if self.file is None:
                self.number += 1
                require(self.number <= MAX_PARTS, "too many prepared release parts")
                require_space(self.directory, "Private part write", PART_BYTES)
                self.file = (self.directory / part_name(self.number)).open("xb")
            chunk = remaining[:PART_BYTES - self.count]
            self.file.write(chunk)
            self.digest.update(chunk)
            self.count += len(chunk)
            remaining = remaining[len(chunk):]
            if self.count == PART_BYTES:
                self.file.close()
                self.file = None
                self.count = 0
        self.total += len(data)
        return len(data)


def write_prepared_tar(archive, work, names):
    for name in sorted(names):
        source = location(work, name)
        size = source.stat().st_size
        require(size < ASSET_LIMIT, "producer file too large")
        entry = tarfile.TarInfo(name)
        entry.size = size
        entry.mode = 0o600
        with source.open("rb") as body:
            archive.addfile(entry, body)


def pack(work, output, *, multipart=False):
    expected_name = PARTS_DIRECTORY if multipart else ASSET
    require(output.name == expected_name and not output.exists(), "unexpected or existing prepared output")
    names = collect(work)
    verify_staged(work, names)
    require(sum(location(work, name).stat().st_size for name in names) <= EXPANDED_LIMIT, "producer output too large")
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        if multipart:
            candidate = Path(staging) / PARTS_DIRECTORY
            candidate.mkdir()
            with PartWriter(candidate) as writer:
                with tarfile.open(fileobj=writer, mode="w|gz", format=tarfile.USTAR_FORMAT) as archive:
                    write_prepared_tar(archive, work, names)
            require(writer.total > 0, "prepared archive is empty")
            candidate.rename(output)
            return writer.digest.hexdigest()
        candidate = Path(staging) / ASSET
        with candidate.open("xb") as target:
            writer = LimitedWriter(target, overflow="Prepared bundle requires private multipart staging")
            with tarfile.open(fileobj=writer, mode="w|gz", format=tarfile.USTAR_FORMAT) as archive:
                write_prepared_tar(archive, work, names)
        asset_size(candidate)
        os.link(candidate, output)
    return sha(output)


def produce(args):
    require(sys.platform == "darwin" and os.uname().machine == "arm64", "the current startup shader translator needs Apple Silicon")
    require(sha(args.icon) == ICON_SHA, "wrong approved icon")
    work = args.work
    require(not (work / "source-work").exists() and not (work / "exported-text").exists(), "producer work must be fresh")
    require(shutil.disk_usage(work).free >= PRIVATE_MIN_FREE, "insufficient private work volume space")
    src = upstream(args.port)
    logs = work / "logs"
    logs.mkdir(exist_ok=True)
    tree = src.prepare_work(work / "source-work", Path(sys.executable), logs)
    # Reuse the same verified stages as build_app.py. A seekable base XCI is
    # still required here. PR #2 currently supplies only partial Linux outputs.
    require(src.identify_game(tree, args.base, args.keys, logs) == "totk", "wrong base title")
    src.check_package(args.base, "totk", "base")
    version, update = src.identify_update(tree, args.update, args.keys, logs)
    require(version == "v143", "wrong update version")
    env = dict(os.environ)
    src.step_code(tree, update, args.keys, env, logs, version=version)
    src.step_data(tree, args.base, args.keys, logs, firmware=args.firmware, update=True)
    src.step_update_data(tree, args.base, update, args.keys, logs, version=version)
    src.step_shaders(tree, logs, version=version)
    src.make_game_data(tree, version, logs, env)
    pack_prepared(work, args.icon, args.output, multipart=args.multipart)


def pack_prepared(work, icon, output, *, multipart=False):
    require(sha(icon) == ICON_SHA, "wrong approved icon")
    target = location(work, ICON)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        require(target.is_file() and not target.is_symlink() and sha(target) == ICON_SHA, "wrong staged icon digest")
    elif icon != target:
        with icon.open("rb") as source, target.open("xb") as staged:
            shutil.copyfileobj(source, staged)
    location(work, "display-name").write_text(DISPLAY_NAME + "\n", encoding="utf-8")
    print(pack(work, output, multipart=multipart))


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("setup", "prepare", "export", "metal", "link", "package", "deliver", "produce", "pack"):
        sub = commands.add_parser(name)
        sub.add_argument("work", type=lambda p: Path(p).resolve())
        if name in ("setup", "metal", "link", "produce"):
            sub.add_argument("port", type=lambda p: Path(p).resolve())
        if name in ("produce", "pack"):
            sub.add_argument("--multipart", action="store_true", help="write private one-GiB parts directly")
            options = ("base", "update", "keys", "firmware", "icon", "output") if name == "produce" else ("icon", "output")
            for option in options:
                sub.add_argument("--" + option, required=True, type=lambda p: Path(p).resolve())
    args = parser.parse_args()
    os.umask(0o077)
    require(args.work.is_dir(), "missing work directory")
    if args.command == "setup":
        setup(args.work, args.port)
    elif args.command == "export":
        export_ios(args.work)
    elif args.command == "metal":
        compile_metal(args.work, args.port)
    elif args.command == "link":
        link_app(args.work, args.port)
    elif args.command == "package":
        package(args.work)
    elif args.command in ("produce", "pack"):
        require("GITHUB_ACTIONS" not in os.environ, "producer must stay outside GitHub Actions")
        if args.command == "produce":
            produce(args)
        else:
            pack_prepared(args.work, args.icon, args.output, multipart=args.multipart)
    else:
        token = os.environ.pop("TOTK_INSTALLATION_TOKEN")
        repo_id = int(os.environ["TOTK_EXPECTED_REPOSITORY_ID"])
        if args.command == "prepare":
            configured_id = os.environ.get("TOTK_PREPARED_RELEASE_ID")
            prepare(args.work, token, repo_id, int(configured_id) if configured_id else None,
                    os.environ["TOTK_PREPARED_SHA256"],
                    published_tag=os.environ.get("TOTK_PREPARED_RELEASE_TAG"),
                    metal_digest=os.environ.get("TOTK_COMPILED_METAL_SHA256") or None)
        else:
            deliver(args.work, token, repo_id, os.environ["GITHUB_RUN_ID"])


if __name__ == "__main__":
    try:
        main()
    except SpaceError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except Exception:
        print("Private route step failed.", file=sys.stderr)
        sys.exit(1)
