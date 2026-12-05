"""Exercise the new public-runner space gates and archive lifetime with fixtures."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import plistlib
import struct
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from test_totk_ios_private_route import route


class PublicSpace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        quiet = redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def write(self, name, body=b"fixture"):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path

    def test_expansion_check_counts_archive_and_allocations_before_writing(self):
        archive = self.work / route.ASSET
        entry = tarfile.TarInfo(route.ICON)
        entry.size = 1
        with tarfile.open(archive, "w:gz") as stream:
            stream.addfile(entry, io.BytesIO(b"a"))
        unit = route.allocation_unit(self.work)
        disk = Mock(free=route.START_RESERVE + unit)
        # This free-space observation is taken with the downloaded archive
        # still on disk. Even one byte needs file and directory allocation.
        with patch.object(route.shutil, "disk_usage", return_value=disk):
            with self.assertRaisesRegex(route.SpaceError, "Archive expansion"):
                route.unpack(archive, self.work)
        self.assertTrue(archive.is_file())
        self.assertFalse(route.location(self.work, route.ICON).exists())

    def test_export_runs_after_the_archive_is_removed(self):
        asset = dict(name=route.ASSET, id=17, size=48, state="uploaded")
        replies = [dict(full_name=route.INPUT, id=123, private=True), dict(id=42, draft=True), [asset]]
        with patch.object(route, "api", side_effect=replies), patch.object(
            route, "download", side_effect=lambda *_: self.write(route.ASSET, b"a" * 48)
        ), patch.object(route, "unpack") as unpack, patch.object(route, "export_space") as export:
            unpack.side_effect = lambda archive, work: self.assertTrue(archive.exists())
            export.side_effect = lambda work: self.assertFalse((work / route.ASSET).exists()) or 0
            route.prepare(self.work, "fixture", 123, 42, "a" * 64)
        self.assertFalse((self.work / route.ASSET).exists())

    def test_guard_kills_build_group_when_free_space_drops(self):
        child = Mock(pid=456)
        child.poll.return_value = None
        context = Mock()
        context.__enter__ = Mock(return_value=child)
        context.__exit__ = Mock(return_value=False)
        budget = 100 * route.MIB
        initial = route.START_RESERVE + budget
        samples = [initial, initial, initial - budget - 1]
        with patch.object(route.shutil, "disk_usage", side_effect=[Mock(free=size) for size in samples]), patch.object(
            route.subprocess, "Popen", return_value=context
        ), patch.object(route.os, "killpg") as kill:
            with self.assertRaisesRegex(route.SpaceError, "exceeded"):
                route.guarded_run(["fixture"], self.work, "Xcode", budget, cwd=self.work, env={}, log=self.work / "log")
        kill.assert_called_once_with(456, route.signal.SIGKILL)
        child.wait.assert_called_once()

    def test_package_reclaims_scratch_and_stores_only_output_files(self):
        self.write("public-workspace-ready")
        self.write("output/TOTK.app/TOTK")
        self.write("output/TOTK.app/GameData/state")
        self.write("output/TOTK-shader-seed/demo_b.metal")
        self.write("source-work/totk/build/ios-derived/fixture")
        self.write("exported-text/fixture")
        self.write("deps-cache/fixture")
        self.write("logs/fixture")
        self.write("tmp/fixture")

        original = route.write_ipa

        def write_after_cleanup(work, app, ipa):
            for name in ("source-work", "exported-text", "deps-cache", "logs", "tmp"):
                self.assertFalse((work / name).exists())
            return original(work, app, ipa)

        with patch.object(route, "verify_app") as verify, patch.object(route, "write_ipa", side_effect=write_after_cleanup):
            route.package(self.work)
        verify.assert_called_once()
        self.assertTrue((self.work / "ipa-verified").is_file())
        self.assertEqual({p.name for p in (self.work / "output").iterdir()}, {"TOTK.ipa", "TOTK-shader-seed.tar.gz"})
        with zipfile.ZipFile(self.work / "output/TOTK.ipa") as archive:
            self.assertEqual(archive.read("Payload/TOTK.app/TOTK"), b"fixture")
        with tarfile.open(self.work / "output/TOTK-shader-seed.tar.gz") as archive:
            self.assertEqual(archive.getnames(), ["TOTK-shader-seed/demo_b.metal"])

    def test_package_refuses_to_clean_an_unmarked_workspace(self):
        retained = self.write("source-work/totk/fixture")
        with self.assertRaisesRegex(ValueError, "disposable public workspace"):
            route.package(self.work)
        self.assertTrue(retained.exists())

    def test_oversized_asset_limit_stops_before_ipa_write(self):
        executable = self.write("output/TOTK.app/TOTK")
        ipa = self.work / "output/TOTK.ipa"
        with patch.object(route, "ASSET_LIMIT", 32):
            with self.assertRaisesRegex(route.SpaceError, "single-asset limit"):
                route.write_ipa(self.work, executable.parent, ipa)
        self.assertFalse(ipa.exists())
        self.assertTrue(executable.exists())

    def test_in_place_verification_checks_arm64_platform(self):
        binary = self.write("output/TOTK.app/TOTK", struct.pack("<4I", 0xfeedfacf, 0x0100000c, 0, 2))
        self.write("output/TOTK.app/Info.plist", plistlib.dumps(dict(
            CFBundleDisplayName=route.DISPLAY_NAME, CFBundleIdentifier="org.macnativegames.totk",
            CFBundleExecutable="TOTK")))
        with patch.object(route.subprocess, "check_output", return_value="    platform IOS\n") as vtool:
            route.verify_app(binary.parent)
        self.assertEqual(vtool.call_args.args[0][-1], binary)
        self.assertFalse((self.work / "verify-executable").exists())

    def test_shader_archive_writer_blocks_crossing_asset_limit(self):
        data = io.BytesIO()
        writer = route.LimitedWriter(data)
        with patch.object(route, "ASSET_LIMIT", 8):
            self.assertEqual(writer.write(b"abc"), 3)
            with self.assertRaisesRegex(route.SpaceError, "single-asset limit"):
                writer.write(b"12345")
        self.assertEqual(data.getvalue(), b"abc")

    def test_metal_cache_removed_but_compatible_seed_retained(self):
        self.write("source-work/totk/build/shader-seed/v143/seed-manifest.json", b'{"files":{"tiny_b.metal":"fixture"}}')
        self.write("source-work/totk/build/shader-seed/v143/tiny_b.metal")
        self.write("tools-path", b"/fixture/bin")
        port = self.work / "port"
        generated = self.work / "source-work/totk/ios/Gen/totk/shader-seed"

        def metal(*args, **kwargs):
            self.assertTrue((generated / "tiny_b.metal").is_file())
            (generated / "tiny_b.metallib").write_bytes(b"fixture")
            (generated / "seed-manifest.json").write_text('{"ios_metallibs":1,"ios_metal_flags":"fixture"}')
            generated.with_name("shader-seed.ios-metallibs").mkdir()

        with patch.object(route, "public_budgets", return_value={"METAL": 4096}), patch.object(
            route, "guarded_run", side_effect=metal
        ):
            route.compile_metal(self.work, port)
        self.assertFalse(generated.with_name("shader-seed.ios-metallibs").exists())
        self.assertTrue((generated / "tiny_b.metallib").is_file())
        data = json.loads((generated / "seed-manifest.json").read_text())
        self.assertEqual(data["ios_sdk"], "iphoneos")
        self.assertEqual(data["ios_source_manifest_sha256"], route.sha(route.location(self.work, route.SEED) / "seed-manifest.json"))
