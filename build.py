#!/usr/bin/env python3
"""Build a standalone executable for the CURRENT operating system using PyInstaller.

PyInstaller does not cross-compile: a build made on Linux produces a Linux binary,
one made on Windows produces a .exe, one made on macOS produces a macOS binary/.app.
To ship all three, run this script on each target OS (locally or via CI).

Usage:
    pip install -r requirements-dev.txt
    python3 build.py
"""
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

APP_NAME = "GitMultiProfileSSH"
ENTRY_POINT = "git_complete_automator.py"


def _cleanup_build_artifacts(root):
    """build/ (PyInstaller's scratch dir) and the generated .spec file are only needed
    while PyInstaller is running — the final binary is what lands in dist/. Since the
    build name embeds the version, each build leaves its own build/<name> and <name>.spec
    behind, and they'd otherwise pile up forever, one per version."""
    build_dir = root / "build"
    if build_dir.exists():
        shutil.rmtree(build_dir)
    for spec_file in root.glob("*.spec"):
        spec_file.unlink()


def _git_tag_version(root):
    """Exact git tag for HEAD (e.g. 'v1.2.3' -> '1.2.3'), or None if HEAD isn't tagged
    or git/the repo isn't available. CI builds are only triggered by pushing a 'v*' tag
    (see azure-pipelines.yml / .github/workflows/build.yml), so this is how release
    builds get their version."""
    try:
        result = subprocess.run(
            ["git", "describe", "--tags", "--exact-match"],
            cwd=root, capture_output=True, text=True, check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    tag = result.stdout.strip()
    return tag.lstrip("v") if tag else None


def _bump_local_version(version_file):
    """No git tag to pin to (a plain local/manual build) -> bump the patch number in
    VERSION so each local build gets a distinct, increasing version."""
    current = version_file.read_text().strip() if version_file.exists() else "0.1.0"
    major, minor, patch = (current.split(".") + ["0", "0"])[:3]
    bumped = f"{major}.{minor}.{int(patch) + 1}"
    version_file.write_text(bumped + "\n")
    return bumped


def get_version(root):
    version = _git_tag_version(root)
    if version is None:
        return _bump_local_version(root / "VERSION")
    # VERSION is bundled into the app (see --add-data below), which reads it at runtime.
    (root / "VERSION").write_text(version + "\n")
    return version


def main():
    root = Path(__file__).resolve().parent
    entry = root / ENTRY_POINT
    if not entry.exists():
        sys.exit(f"Could not find {ENTRY_POINT} next to build.py")

    system = platform.system()
    version = get_version(root)
    exe_name = f"{APP_NAME}-{version}"
    # Not a real AppImage (no appimagetool/desktop integration) — just the plain onefile
    # binary named with a .AppImage suffix so file managers show an executable icon and
    # offer a "run" click, instead of a generic file icon.
    if system == "Linux":
        pyinstaller_name = f"{exe_name}.AppImage"
    elif system == "Darwin":
        # The bundle name stays version-free so its path in /Applications is stable
        # across updates; the version lives in the DMG name instead.
        pyinstaller_name = APP_NAME
    else:
        pyinstaller_name = exe_name
    print(f"Building a standalone {system} executable for {APP_NAME} v{version}...\n")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir" if system == "Darwin" else "--onefile",
        "--windowed",
        "--name", pyinstaller_name,
        # customtkinter ships its own theme JSON files and fonts as package data;
        # PyInstaller won't pick those up automatically without this.
        "--collect-all", "customtkinter",
        # ensure_gitleaks() downloads over HTTPS with certifi's CA bundle; the frozen
        # app's bundled Python finds no OS trust store at its build-time paths, so
        # without the bundle inside the app every download fails with
        # SSL: CERTIFICATE_VERIFY_FAILED (seen on macOS 1.2.1).
        "--collect-data", "certifi",
        # Read at runtime: VERSION for the app's own version, icons for the window icon.
        "--add-data", f"{root / 'VERSION'}{os.pathsep}.",
        "--add-data", f"{root / 'assets' / 'icon.png'}{os.pathsep}assets",
        "--add-data", f"{root / 'assets' / 'icon.ico'}{os.pathsep}assets",
    ]
    # Executable/bundle icon; Linux binaries have no embedded icon (the window icon covers it).
    if system == "Windows":
        cmd += ["--icon", str(root / "assets" / "icon.ico")]
    elif system == "Darwin":
        cmd += ["--icon", str(root / "assets" / "icon.icns")]
    cmd.append(str(entry))
    subprocess.run(cmd, check=True, cwd=root)
    _cleanup_build_artifacts(root)

    dist_dir = root / "dist"
    if system == "Windows":
        binary = dist_dir / f"{exe_name}.exe"
    elif system == "Darwin":
        app_bundle = dist_dir / f"{pyinstaller_name}.app"
        # Ad-hoc codesign (signingIdentity "-", same as the matematicas-teacher app):
        # no Apple Developer certificate, so Gatekeeper still asks for right-click ->
        # Open on first run, but the bundle is signed and self-consistent. Hardened
        # runtime is left off on purpose — ad-hoc-signed libs are rejected under it.
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app_bundle)], check=True, cwd=root)
        subprocess.run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app_bundle)], check=True, cwd=root)
        # hdiutil is macOS-only, so the DMG is assembled here (on a real Mac or the CI
        # macOS runner), never cross-compiled from Linux. The staging folder holds the
        # .app plus an "Applications" symlink so the mounted volume shows the usual
        # drag-to-Applications layout.
        staging = dist_dir / "staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir()
        shutil.copytree(app_bundle, staging / app_bundle.name)
        os.symlink("/Applications", staging / "Applications")
        binary = dist_dir / f"{exe_name}-macos.dmg"
        subprocess.run([
            "hdiutil", "create",
            "-volname", "Git Multi-Profile SSH",
            "-srcfolder", str(staging),
            "-fs", "HFS+",
            "-format", "UDZO",
            "-ov", str(binary),
        ], check=True, cwd=root)
        shutil.rmtree(staging)
        # The DMG already contains the bundle; drop the loose .app AND the onedir folder
        # PyInstaller also leaves in dist/, so dist/ holds only the single .dmg asset.
        # Otherwise their contents leak into the release as individual files (and a
        # 0-byte one makes action-gh-release fail).
        for d in dist_dir.iterdir():
            if d.is_dir():
                shutil.rmtree(d)
    else:
        binary = dist_dir / pyinstaller_name
    print(f"\nDone. Executable: {binary}")

    if system == "Darwin":
        print("Note: the app is not notarized, so Gatekeeper blocks the first launch.")
        print("Copy it to /Applications, then right-click -> Open (macOS 14-) or System Settings ->")
        print("Privacy & Security -> Open Anyway (macOS 15+), or run:")
        print("  xattr -dr com.apple.quarantine /Applications/GitMultiProfileSSH.app")
    elif system == "Windows":
        print("Note: unsigned .exe files may trigger a Windows SmartScreen warning")
        print("('More info' -> 'Run anyway' to bypass it).")
    elif system == "Linux":
        print(f"Note: mark it executable if needed: chmod +x '{binary}'")


if __name__ == "__main__":
    main()
