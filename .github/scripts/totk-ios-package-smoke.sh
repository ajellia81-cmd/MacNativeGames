#!/usr/bin/env bash
# Exercises the device linker and package layout without any game inputs.
set -euo pipefail

scratch="$(mktemp -d "$RUNNER_TEMP/totk-package-smoke.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT
source_dir=games/totk/ios/Sources
tools_dir=games/totk/ios/tools
app="$scratch/Payload/TOTKSynthetic.app"
mkdir -p "$app"
sdk="$(xcrun --sdk iphoneos --show-sdk-path)"
target=(-target arm64-apple-ios26.0 -isysroot "$sdk")

cat > "$scratch/smoke.m" <<'OBJC'
#import <UIKit/UIKit.h>
#import "picture_settings.h"

int main(int argc, char **argv) {
    @autoreleasepool {
        pp_picture picture = totk_current_picture(NULL, NULL);
        if (picture.fps != 30 && picture.fps != 60) return 1;
        return UIApplicationMain(argc, argv, nil, nil);
    }
}
OBJC

xcrun --sdk iphoneos clang "${target[@]}" -c "$source_dir/picture_profile.c" -o "$scratch/profile.o"
xcrun --sdk iphoneos clang "${target[@]}" -fobjc-arc -DTOTK_GAME_V143=1 \
    -I "$source_dir" "$scratch/smoke.m" "$source_dir/picture_settings.m" "$scratch/profile.o" \
    -framework UIKit -framework Foundation -o "$app/TOTKSynthetic"
test "$(xcrun lipo -archs "$app/TOTKSynthetic")" = arm64
xcrun vtool -show-build "$app/TOTKSynthetic" | tee "$scratch/macho.txt"
grep -Eq 'platform[[:space:]]+IOS[[:space:]]*$' "$scratch/macho.txt"

PYTHONPATH="$tools_dir" python3 - "$scratch" <<'PY'
import plistlib
import sys
from pathlib import Path

from build_ipa import stage_romfs

root = Path(sys.argv[1])
app = root / "Payload/TOTKSynthetic.app"
info = {
    "CFBundleIdentifier": "org.macnativegames.synthetic-package-test",
    "CFBundleName": "TOTK Synthetic Package Test",
    "CFBundleExecutable": "TOTKSynthetic",
    "CFBundlePackageType": "APPL",
    "CFBundleVersion": "1",
    "CFBundleShortVersionString": "1.0",
    "CFBundleSupportedPlatforms": ["iPhoneOS"],
    "MinimumOSVersion": "26.0",
    "UIDeviceFamily": [1],
}
(app / "Info.plist").write_bytes(plistlib.dumps(info))
fixture = root / "fixture"
fixture.mkdir()
(fixture / "romfs.bin").write_bytes(b"synthetic external image")
(fixture / "romfs.bin.000").write_bytes(b"synthetic external fragment")
(fixture / "index.json").write_bytes(b"{}")
(fixture / "runtime-index.bin").write_bytes(b"synthetic runtime index")
stage_romfs(fixture, app / "GameData/romfs", True)
PY

(cd "$scratch" && /usr/bin/zip -q -r -0 TOTK-synthetic-smoke.ipa Payload)
python3 - "$scratch/TOTK-synthetic-smoke.ipa" <<'PY'
import plistlib
import sys
import zipfile

prefix = "Payload/TOTKSynthetic.app/"
with zipfile.ZipFile(sys.argv[1]) as ipa:
    assert ipa.testzip() is None
    assert {item.filename for item in ipa.infolist() if not item.is_dir()} == {
        prefix + "Info.plist", prefix + "TOTKSynthetic",
        prefix + "GameData/romfs/index.json", prefix + "GameData/romfs/runtime-index.bin",
    }
    info = plistlib.loads(ipa.read(prefix + "Info.plist"))
    assert info["CFBundleExecutable"] == "TOTKSynthetic"
    assert ipa.read(prefix + "TOTKSynthetic")[:4] == bytes.fromhex("cffaedfe")
print("Synthetic iPhoneOS ARM64 link and IPA layout verified. Fixture is discarded after this step.")
PY
