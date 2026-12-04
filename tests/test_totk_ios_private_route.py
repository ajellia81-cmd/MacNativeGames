import hashlib
import importlib.util
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location("route", Path(__file__).parents[1] / "scripts/totk-ios-private-route.py")
route = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(route)


class PrivateRouteTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()

    def write(self, name, data=b"fixture"):
        target = route.location(self.work, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def fixture(self):
        for name in route.REQUIRED:
            self.write(name)
        for name in (
            route.SEED + "test_b.metal", route.SEED + "test_b.json", route.SEED + "test.variants",
            route.PATCH + "-out/1280x720/manifest.tsv",
        ):
            self.write(name)
        for index in range(6):
            self.write(route.FONTS + f"{index}.bfttf")
        for module in ("main", "sdk", "subsdk3"):
            for suffix in ("patched.bin", "fixups.tsv"):
                self.write(f"{route.REWRITTEN}{module}.{suffix}")
        self.write("display-name", (route.DISPLAY_NAME + "\n").encode())

    def test_producer_to_verified_staging_without_raw_files(self):
        self.fixture()
        excluded = [route.ROMFS + "romfs.bin.00", route.PATCH + "/base.xci", route.SEED + "prod.keys",
                    route.EXPORTS + "main.x0.bin", "export-manifest.sha256"]
        for name in excluded:
            self.write(name)
        archive = self.root / route.ASSET
        staged = self.root / "staged"
        staged.mkdir()
        with patch.object(route, "ICON_SHA", hashlib.sha256(b"fixture").hexdigest()):
            expected = route.pack(self.work, archive)
            self.assertEqual(expected, route.sha(archive))
            route.unpack(archive, staged)
        with tarfile.open(archive) as tar:
            self.assertTrue(set(tar.getnames()).isdisjoint(excluded))
        for name in route.collect(self.work):
            self.assertEqual(route.location(self.work, name).read_bytes(), route.location(staged, name).read_bytes())

    def test_stage_rejects_unsafe_member_and_duplicates(self):
        cases = [
            ("../outside", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
            (route.ROMFS + "romfs.bin.01", tarfile.REGTYPE), (route.PATCH + "/prod.keys", tarfile.REGTYPE),
            (route.ICON, tarfile.SYMTYPE), (route.ICON, tarfile.LNKTYPE),
            (route.ICON, tarfile.REGTYPE),
        ]
        for index, (path, kind) in enumerate(cases):
            with self.subTest(path=path, kind=kind):
                archive = self.root / f"{index}.tar.gz"
                target = self.root / str(index)
                target.mkdir()
                with tarfile.open(archive, "w:gz") as stream:
                    entry = tarfile.TarInfo(path)
                    entry.type = kind
                    stream.addfile(entry)
                    if path == route.ICON and kind == tarfile.REGTYPE:
                        stream.addfile(entry)
                with self.assertRaisesRegex(ValueError, "blocked|duplicate"):
                    route.unpack(archive, target)

    def test_producer_rejects_unpaired_rewritten_module(self):
        self.fixture()
        route.location(self.work, route.REWRITTEN + "main.fixups.tsv").unlink()
        with patch.object(route, "ICON_SHA", hashlib.sha256(b"fixture").hexdigest()):
            with self.assertRaisesRegex(ValueError, "module pairs"):
                route.pack(self.work, self.root / route.ASSET)

    def test_export_passes_only_rewritten_modules_and_tables_to_native_host(self):
        self.fixture()
        self.work.joinpath("logs").mkdir()

        def export(command, work, phase, budget, *, cwd, env, **kwargs):
            self.assertEqual(command, [cwd / "build/totk-native-v143", route.location(self.work, route.REWRITTEN), "export-ios"])
            self.assertEqual(env["TOTK_GAME_DATA"], str(route.location(self.work, route.DATA)))
            self.assertEqual(env["TOTK_RENDER_RES"], "1280x720")
            self.assertNotIn("TOTK_INSTALLATION_TOKEN", env)
            self.assertNotIn("TOTK_ROMFS", env)
            for module in ("main", "sdk", "subsdk3"):
                for segment in ("x0.bin", "x1.bin"):
                    self.write(route.EXPORTS + f"{module}.{segment}")

        with patch.dict(route.os.environ, {"TOTK_INSTALLATION_TOKEN": "fixture", "TOTK_ROMFS": "/ignored/image"}):
            with patch.object(route, "guarded_run", side_effect=export) as run:
                route.export_ios(self.work)
                run.assert_called_once()
        manifest = route.location(self.work, route.EXPORTS + "export-manifest.json")
        self.assertEqual(json.loads(manifest.read_text())["version"], "v143")
        self.assertEqual(self.work.joinpath("export-manifest.sha256").read_text().strip(), route.sha(manifest))

    def test_download_scopes_bearer_and_verifies_digest(self):
        redirect = Mock(status=302)
        redirect.getheader.return_value = "https://release-assets.githubusercontent.com/asset?fixture"
        body = Mock(status=200)
        body.read.side_effect = [b"asset", b""]
        with patch.object(route, "connection", side_effect=[(Mock(), redirect), (Mock(), body)]) as request:
            with self.assertRaisesRegex(ValueError, "digest"):
                route.download("fake-token", 31, 5, "0" * 64, self.root / route.ASSET)
            first, second = request.call_args_list
            self.assertEqual(first.args[3]["Authorization"], "Bearer fake-token")
            self.assertEqual(second.args[0], "release-assets.githubusercontent.com")
            self.assertNotIn("Authorization", second.args[3])
        redirect.getheader.return_value = "https://example.invalid/asset"
        with patch.object(route, "connection", return_value=(Mock(), redirect)) as request:
            with self.assertRaisesRegex(ValueError, "redirect"):
                route.download("fake-token", 31, 5, "0" * 64, self.root / route.ASSET)
            self.assertEqual(request.call_count, 1)

    def test_prepare_requires_separate_single_asset_and_disk_floor(self):
        disk = Mock(free=route.START_RESERVE)
        with patch.object(route.shutil, "disk_usage", return_value=disk), patch.object(route, "api") as api:
            with self.assertRaisesRegex(ValueError, "pinned prepared release"):
                route.prepare(self.work, "fake", 1, route.RAW_RELEASE, "0" * 64)
            api.assert_not_called()
            api.side_effect = [
                {"full_name": route.INPUT, "id": 1, "private": True},
                {"id": 42, "draft": True},
                [{"name": "base.xci", "state": "uploaded"}],
            ]
            with patch.object(route, "download") as download:
                with self.assertRaisesRegex(ValueError, "one prepared bundle"):
                    route.prepare(self.work, "fake", 1, 42, "0" * 64)
                download.assert_not_called()
            disk.free -= 1
            with self.assertRaisesRegex(ValueError, "available bytes"):
                route.prepare(self.work, "fake", 1, 42, "0" * 64)
            self.assertEqual(api.call_count, 3)

    def test_delivery_is_draft_only_and_deletes_own_draft_on_upload_failure(self):
        self.write("ipa-verified")
        self.write("output/TOTK.ipa")
        self.write("output/TOTK-shader-seed.tar.gz")
        records = [
            {"full_name": route.OUTPUT, "id": 2, "private": True},
            {"id": 69, "draft": True}, None,
        ]
        with patch.object(route, "api", side_effect=records) as api, patch.object(
            route, "upload", side_effect=ValueError("simulated upload failure")
        ):
            with self.assertRaisesRegex(ValueError, "simulated"):
                route.deliver(self.work, "fake", 2, "4242")
        self.assertEqual(api.call_args_list[1].args[2], f"/repos/{route.OUTPUT}/releases")
        self.assertIs(api.call_args_list[1].args[4]["draft"], True)
        self.assertEqual(api.call_args_list[2].args[1:4], ("DELETE", f"/repos/{route.OUTPUT}/releases/69", 204))

    def test_output_upload_has_fixed_private_repo_and_no_redirect(self):
        response = Mock(status=201)
        response.read.return_value = json.dumps({"name": "TOTK.ipa", "size": 7, "state": "uploaded"}).encode()
        path = self.write("output/TOTK.ipa")
        with patch.object(route, "connection", return_value=(Mock(), response)) as request:
            route.upload("fake-token", 69, path)
            self.assertEqual(request.call_args.args[:3], (
                "uploads.github.com", "POST", f"/repos/{route.OUTPUT}/releases/69/assets?name=TOTK.ipa",
            ))
            response.status = 302
            with self.assertRaisesRegex(ValueError, "upload failed"):
                route.upload("fake-token", 69, path)
            self.assertEqual(request.call_count, 2)
