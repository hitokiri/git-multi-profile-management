"""Offline checks for the in-app updater helpers. Run: python tests/test_update.py

Pure logic (version compare, asset pick, install-target detection) plus, on macOS, a real
hdiutil/ditto round-trip of the bundle swap using a locally created DMG. No network needed."""
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
tmp = tempfile.mkdtemp()
os.environ["XDG_DATA_HOME"] = tmp  # keep the app data folder inside the temp dir
import git_complete_automator as g  # noqa: E402

# Version comparison: numeric per segment, so 1.2.10 > 1.2.9 (string compare would get it wrong)
assert g.version_tuple("v1.2.10") > g.version_tuple("1.2.9")
assert g.version_tuple("1.2.2") == g.version_tuple("v1.2.2")
assert g.version_tuple("1.10.0") > g.version_tuple("1.9.9")
try:
    g.version_tuple("beta")
    raise AssertionError("non-numeric version should raise ValueError")
except ValueError:
    pass

# Asset selection per OS from a fake release
release = {"assets": [
    {"name": "GitMultiProfileSSH-1.3.0-macos.dmg"},
    {"name": "GitMultiProfileSSH-1.3.0.exe"},
    {"name": "GitMultiProfileSSH-1.3.0.AppImage"},
]}
assert g.pick_update_asset(release, "darwin")["name"].endswith(".dmg")
assert g.pick_update_asset(release, "win32")["name"].endswith(".exe")
assert g.pick_update_asset(release, "linux")["name"].endswith(".AppImage")
assert g.pick_update_asset({"assets": []}, "linux") is None

# Install-target detection against simulated layouts
real_platform, real_executable = sys.platform, sys.executable
real_appimage = os.environ.get("APPIMAGE")
try:
    sys.platform = "darwin"
    sys.executable = os.path.join(tmp, "GitMultiProfileSSH.app", "Contents", "MacOS", "GitMultiProfileSSH")
    kind, dest = g.update_install_info()
    # update_install_info resolves symlinks (/var -> /private/var on macOS), so compare resolved
    assert (kind, dest) == ("macos_app", os.path.realpath(os.path.join(tmp, "GitMultiProfileSSH.app"))), (kind, dest)
    sys.executable = os.path.join(tmp, "loose-binary")  # not a bundle layout
    assert g.update_install_info() == (None, None)
    sys.platform = "win32"
    sys.executable = os.path.join(tmp, "GitMultiProfileSSH-1.3.0.exe")
    assert g.update_install_info() == ("windows_exe", os.path.realpath(sys.executable))
    sys.platform = "linux"
    os.environ["APPIMAGE"] = os.path.join(tmp, "GitMultiProfileSSH-1.3.0.AppImage")
    assert g.update_install_info() == ("appimage", os.environ["APPIMAGE"])
    del os.environ["APPIMAGE"]
    assert g.update_install_info() == (None, None)  # plain binary: nothing reliable to replace
finally:
    sys.platform, sys.executable = real_platform, real_executable
    if real_appimage is not None:
        os.environ["APPIMAGE"] = real_appimage

if sys.platform == "darwin":
    # Real swap machinery: build a DMG with a fake "new" app, run _install_update_macos
    # against a fake installed bundle, and check the directory rename-swap result.
    stage = os.path.join(tmp, "stage")
    fake_new_app = os.path.join(stage, "GitMultiProfileSSH.app")
    os.makedirs(os.path.join(fake_new_app, "Contents", "MacOS"))
    with open(os.path.join(fake_new_app, "marker.txt"), "w") as f:
        f.write("new")
    dmg = os.path.join(tmp, "update.dmg")
    subprocess.run(["hdiutil", "create", "-volname", "Git Multi-Profile SSH", "-srcfolder", stage,
                    "-fs", "HFS+", "-format", "UDZO", "-ov", dmg], check=True, capture_output=True)
    installed = os.path.join(tmp, "GitMultiProfileSSH.app")
    os.makedirs(os.path.join(installed, "Contents", "MacOS"))
    with open(os.path.join(installed, "marker.txt"), "w") as f:
        f.write("old")
    g._install_update_macos(dmg, installed)
    assert open(os.path.join(installed, "marker.txt")).read() == "new"
    assert not os.path.exists(installed + ".new")
    assert not os.path.exists(installed + ".old")  # cleaned up right after the swap

    # A stale .old from a previous update is removed at start (cleanup_old_installs)
    stale_old = installed + ".old"
    os.makedirs(stale_old)
    sys.platform = "darwin"
    sys.executable = os.path.join(installed, "Contents", "MacOS", "GitMultiProfileSSH")
    try:
        g.cleanup_old_installs()
    finally:
        sys.platform, sys.executable = real_platform, real_executable
    assert not os.path.exists(stale_old)

print("ok: updater helpers")
