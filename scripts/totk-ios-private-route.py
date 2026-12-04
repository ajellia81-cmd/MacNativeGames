"""Move only the reviewed first-build inputs and outputs between private releases."""

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlencode, urlsplit

PIN = "c133d1fff0df8e980abd2fd00b44c62532f3c64f"
OWNER = "ajellia81-cmd"
INPUT = f"{OWNER}/totk-ios-private-inputs"
OUTPUT = f"{OWNER}/totk-ios-private-build"
RAW_RELEASE = 467314777
ASSET = "totk-v143-prepared.tar.gz"
DISPLAY_NAME = "젤다의 전설 티어스 오브 더 킹덤"
ICON_SHA = "45130d5b99b50f53e63a22702ad8b86364850c6e067c9bc7db9743b88e0fcbc2"
ASSET_LIMIT = 2 * 1024**3
EXPANDED_LIMIT = 8 * 1024**3
MIN_FREE = 60 * 1024**3
CHUNK = 1024**2
API = "api.github.com"
UPLOADS = "uploads.github.com"
CDN = {"release-assets.githubusercontent.com", "objects.githubusercontent.com", "github-cloud.s3.amazonaws.com"}
DATA = "tree/build/game-data/v143/"
SEED = "tree/build/shader-seed/v143/"
ROMFS = "tree/extracted/v143/romfs/"
PATCH = "tree/extracted/v143/romfs-patches"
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
    require(any(n.startswith(PATCH + "-out/") and n.endswith("/manifest.tsv") for n in names), "missing output overlays")
    require(location(work, "display-name").read_text(encoding="utf-8").rstrip("\n") == DISPLAY_NAME, "wrong display name")
    require(sha(location(work, ICON)) == ICON_SHA, "wrong approved icon digest")
    names_by_suffix = [
        {name.removeprefix(REWRITTEN).removesuffix(suffix) for name in names
         if name.startswith(REWRITTEN) and name.endswith(suffix)}
        for suffix in (".patched.bin", ".fixups.tsv")
    ]
    require({"main", "sdk"} <= names_by_suffix[0] == names_by_suffix[1], "incomplete rewritten module pairs")


def unpack(archive, work):
    names = set()
    total = 0
    with tarfile.open(archive, "r|gz") as source:
        for member in source:
            name = member.name
            require(member.type == tarfile.REGTYPE and not member.sparse and allowed(name), "blocked archive member")
            require(name not in names and len(names) < 250_000, "duplicate or excessive archive members")
            total += member.size
            require(0 <= member.size < ASSET_LIMIT and total <= EXPANDED_LIMIT, "prepared archive is too large")
            target = location(work, name)
            require(target.resolve().is_relative_to(work.resolve()), "unsafe staging target")
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as entry, target.open("xb") as output:
                shutil.copyfileobj(entry, output, CHUNK)
            names.add(name)
    verify_staged(work, names)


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


def download(token, asset, expected_size, expected_digest, output):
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
        with output.open("xb") as target:
            while block := response.read(CHUNK):
                received += len(block)
                require(received <= expected_size, "release asset exceeds declared size")
                target.write(block)
                digest.update(block)
        require(received == expected_size and digest.hexdigest() == expected_digest, "release asset digest or size mismatch")
    finally:
        conn.close()


def prepare(work, token, repo_id, release_id, digest):
    require(release_id > 0 and release_id != RAW_RELEASE and HEX.fullmatch(digest), "expected a pinned prepared release")
    require(shutil.disk_usage(work).free >= MIN_FREE, "insufficient space before staging")
    verify_repository(token, INPUT, repo_id)
    endpoint = f"/repos/{INPUT}/releases/{release_id}"
    release = api(token, "GET", endpoint, 200)
    require(release.get("id") == release_id and release.get("draft") is True, "expected a separate prepared draft")
    assets = api(token, "GET", endpoint + "/assets?per_page=2", 200)
    require(len(assets) == 1 and assets[0].get("name") == ASSET and assets[0].get("state") == "uploaded",
            "expected exactly one prepared bundle")
    asset = assets[0]
    require(type(asset.get("id")) is int and asset["id"] > 0, "invalid prepared asset ID")
    require(type(asset.get("size")) is int and 0 < asset["size"] < ASSET_LIMIT, "invalid prepared asset size")
    archive = work / ASSET
    try:
        download(token, asset["id"], asset["size"], digest, archive)
        unpack(archive, work)
    finally:
        archive.unlink(missing_ok=True)
    require(shutil.disk_usage(work).free >= MIN_FREE, "insufficient space after staging")


def upstream(port):
    head = subprocess.check_output(["git", "-C", port, "rev-parse", "HEAD"], text=True).strip()
    require(head == PIN, "wrong public source commit")
    sys.path.insert(0, str(port))
    import build_app
    return build_app


def setup(work, port):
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
    seed_root = output / "TOTK-shader-seed"
    asset_size(ipa)
    require(seed_root.is_dir() and not seed_root.is_symlink(), "missing external shader seed")
    seed = output / "TOTK-shader-seed.tar.gz"
    with tarfile.open(seed, "x:gz") as archive:
        for file in sorted(seed_root.rglob("*")):
            require(not file.is_symlink(), "unsafe shader output")
            if file.is_file():
                archive.add(file, arcname=file.relative_to(output), recursive=False)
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
    exports.mkdir()
    # The loader reads tables and rewritten modules, patches and exports
    # them, then returns before boot or RomFS access. Do not give it tokens,
    # key paths, inherited application overrides or original game archives.
    environment = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR") if name in os.environ}
    environment.update(
        TOTK_GAME_DATA=str(location(work, DATA)),
        TOTK_EXPORT_IOS=str(exports),
        TOTK_RENDER_RES="1280x720",
    )
    with (work / "logs" / "export-ios.log").open("xb") as log:
        subprocess.run([host, rewritten, "export-ios"], cwd=tree, env=environment,
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    make_manifest(work)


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


def pack(work, output):
    require(output.name == ASSET and not output.exists(), "unexpected or existing prepared archive")
    names = collect(work)
    verify_staged(work, names)
    require(sum(location(work, name).stat().st_size for name in names) <= EXPANDED_LIMIT, "producer output too large")
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        candidate = Path(staging) / ASSET
        with tarfile.open(candidate, "x:gz", format=tarfile.USTAR_FORMAT, dereference=True) as archive:
            for name in sorted(names):
                source = location(work, name)
                asset_size_if_nonempty = source.stat().st_size
                require(asset_size_if_nonempty < ASSET_LIMIT, "producer file too large")
                entry = tarfile.TarInfo(name)
                entry.size = asset_size_if_nonempty
                entry.mode = 0o600
                with source.open("rb") as body:
                    archive.addfile(entry, body)
        asset_size(candidate)
        os.link(candidate, output)
    return sha(output)


def produce(args):
    require(sys.platform == "darwin" and os.uname().machine == "arm64", "the current startup shader translator needs Apple Silicon")
    require(sha(args.icon) == ICON_SHA, "wrong approved icon")
    work = args.work
    require(not (work / "source-work").exists() and not (work / "exported-text").exists(), "producer work must be fresh")
    require(shutil.disk_usage(work).free >= MIN_FREE, "insufficient private work volume space")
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
    pack_prepared(work, args.icon, args.output)


def pack_prepared(work, icon, output):
    require(sha(icon) == ICON_SHA, "wrong approved icon")
    target = location(work, ICON)
    target.parent.mkdir(parents=True, exist_ok=True)
    if icon != target:
        with icon.open("rb") as source, target.open("xb") as staged:
            shutil.copyfileobj(source, staged)
    location(work, "display-name").write_text(DISPLAY_NAME + "\n", encoding="utf-8")
    print(pack(work, output))


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("setup", "prepare", "export", "deliver", "produce", "pack"):
        sub = commands.add_parser(name)
        sub.add_argument("work", type=lambda p: Path(p).resolve())
        if name in ("setup", "produce"):
            sub.add_argument("port", type=lambda p: Path(p).resolve())
        if name in ("produce", "pack"):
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
    elif args.command in ("produce", "pack"):
        require("GITHUB_ACTIONS" not in os.environ, "producer must stay outside GitHub Actions")
        if args.command == "produce":
            produce(args)
        else:
            pack_prepared(args.work, args.icon, args.output)
    else:
        token = os.environ.pop("TOTK_INSTALLATION_TOKEN")
        repo_id = int(os.environ["TOTK_EXPECTED_REPOSITORY_ID"])
        if args.command == "prepare":
            prepare(args.work, token, repo_id, int(os.environ["TOTK_PREPARED_RELEASE_ID"]), os.environ["TOTK_PREPARED_SHA256"])
        else:
            deliver(args.work, token, repo_id, os.environ["GITHUB_RUN_ID"])


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("Private route step failed.", file=sys.stderr)
        sys.exit(1)
