# -*- coding: utf-8 -*-
import os
import re
import sys
import json
import queue
import base64
import shutil
import threading
import subprocess
import webbrowser
import customtkinter as ctk
from tkinter import messagebox, filedialog, simpledialog, PhotoImage, TclError

# Visual setup
ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")

THEME_FILE = os.path.expanduser("~/.git_multiprofile_theme")
LANG_FILE = os.path.expanduser("~/.git_multiprofile_lang")
GITHUB_COM = "github.com"

# PyInstaller unpacks bundled data files under sys._MEIPASS; from source they sit next to this file.
RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def _read_app_version():
    try:
        with open(os.path.join(RESOURCE_DIR, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "dev"
    except OSError:
        return "dev"


APP_VERSION = _read_app_version()


# ----------------------------------------------------------------------
# Secret scanning (gitleaks): the app installs/updates the gitleaks binary in
# its own data folder and points each protected profile's core.hooksPath at a
# hook folder it manages. Scanning is 100% local; the network is only used to
# download/update the gitleaks binary itself from its official GitHub release.
# ----------------------------------------------------------------------

GITLEAKS_REPO_API = "https://api.github.com/repos/gitleaks/gitleaks/releases/latest"

# Client-side hooks that git would otherwise stop running from .git/hooks once
# core.hooksPath points elsewhere (git-lfs, for example, installs several of these).
CHAINED_HOOKS = (
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit", "pre-merge-commit",
    "prepare-commit-msg", "commit-msg", "post-commit", "pre-rebase", "post-checkout",
    "post-merge", "pre-push", "pre-auto-gc", "post-rewrite", "reference-transaction",
)


def app_data_dir():
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "GitMultiProfileSSH")


def gitleaks_paths():
    root = os.path.join(app_data_dir(), "gitleaks")
    exe = "gitleaks.exe" if sys.platform == "win32" else "gitleaks"
    return {
        "root": root,
        "bin": os.path.join(root, exe),
        "version": os.path.join(root, "VERSION"),
        "hooks": os.path.join(root, "hooks"),
    }


def gitleaks_asset_name(version, system=None, machine=None):
    """Release asset for this OS/CPU, e.g. 'gitleaks_8.30.1_linux_x64.tar.gz'; None if unsupported."""
    import platform
    system = system or sys.platform
    machine = (machine or platform.machine()).lower()
    os_name = "windows" if system == "win32" else "darwin" if system == "darwin" else "linux" if system.startswith("linux") else None
    arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(machine)
    if not os_name or not arch:
        return None
    ext = "zip" if os_name == "windows" else "tar.gz"
    return f"gitleaks_{version}_{os_name}_{arch}.{ext}"


def installed_gitleaks_version():
    paths = gitleaks_paths()
    if not os.path.isfile(paths["bin"]):
        return None
    try:
        with open(paths["version"], encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _hook_chain_snippet(name):
    # --git-common-dir is the real .git folder (also from a worktree), unaffected by core.hooksPath.
    return (
        f'repo_hook="$(git rev-parse --git-common-dir)/hooks/{name}"\n'
        'if [ -x "$repo_hook" ]; then exec "$repo_hook" "$@"; fi\n'
        "exit 0\n"
    )


def build_hook_scripts(gitleaks_bin):
    """{hook name: script}. pre-commit runs gitleaks then chains to the repo's own hook; the rest only chain."""
    header = "#!/bin/sh\n# Managed by Git Multi-Profile & SSH Automator; rewritten on every app start.\n"
    bin_path = gitleaks_bin.replace("\\", "/")
    pre_commit = header + (
        f'GITLEAKS="{bin_path}"\n'
        'if [ -x "$GITLEAKS" ]; then\n'
        '    if ! "$GITLEAKS" git --pre-commit --staged --redact --no-banner --verbose; then\n'
        '        echo "" >&2\n'
        '        echo "[Git Multi-Profile] Commit blocked: gitleaks found a possible secret (see above)." >&2\n'
        '        echo "  Remove it from the staged files. If it is a false positive: git commit --no-verify" >&2\n'
        "        exit 1\n"
        "    fi\n"
        "else\n"
        '    echo "[Git Multi-Profile] gitleaks is not installed yet; secret scan skipped." >&2\n'
        "fi\n"
    ) + _hook_chain_snippet("pre-commit")
    scripts = {name: header + _hook_chain_snippet(name) for name in CHAINED_HOOKS}
    scripts["pre-commit"] = pre_commit
    return scripts


def write_hook_scripts():
    paths = gitleaks_paths()
    os.makedirs(paths["hooks"], exist_ok=True)
    for name, body in build_hook_scripts(paths["bin"]).items():
        hook = os.path.join(paths["hooks"], name)
        with open(hook, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        os.chmod(hook, 0o755)


def _extract_gitleaks_binary(archive_path, exe, dest):
    """Copies only the `exe` file out of the release archive into dest (no path from the archive is trusted)."""
    import tarfile
    import zipfile
    if archive_path.endswith(".zip"):
        with zipfile.ZipFile(archive_path) as z:
            member = next(n for n in z.namelist() if os.path.basename(n) == exe)
            with z.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    else:
        with tarfile.open(archive_path, "r:gz") as t:
            member = next(m for m in t.getmembers() if m.isfile() and os.path.basename(m.name) == exe)
            with t.extractfile(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    os.chmod(dest, 0o755)


def _https_context():
    """TLS context for the gitleaks HTTPS downloads.

    Uses certifi's CA bundle when available: a frozen app (PyInstaller) bundles its own
    Python, which looks for CA certificates at build-time paths that don't exist inside
    the bundle — without a bundled trust store every download fails with
    SSL: CERTIFICATE_VERIFY_FAILED. Source installs get certifi from requirements.txt;
    without it we fall back to the platform default (fine for system Pythons)."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def ensure_gitleaks(timeout=20):
    """Installs or updates gitleaks if a newer release exists, and (re)writes the hook scripts.
    Runs in a worker thread. Returns ("ok", version, change) with change None/"installed"/"updated",
    or ("error", message, None); offline with a working install is still "ok" (it keeps protecting)."""
    import hashlib
    import urllib.request
    paths = gitleaks_paths()
    os.makedirs(paths["root"], exist_ok=True)
    write_hook_scripts()
    installed = installed_gitleaks_version()
    ctx = _https_context()
    try:
        req = urllib.request.Request(GITLEAKS_REPO_API, headers={"Accept": "application/vnd.github+json", "User-Agent": "GitMultiProfileSSH"})
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            release = json.load(r)
        latest = release["tag_name"].lstrip("v")
        if latest == installed:
            return ("ok", installed, None)
        name = gitleaks_asset_name(latest)
        asset = next((a for a in release["assets"] if a["name"] == name), None)
        if asset is None:
            raise RuntimeError(f"no gitleaks build for this system ({name})")
        expected = (asset.get("digest") or "").removeprefix("sha256:")
        if not expected:
            raise RuntimeError("release asset has no sha256 digest to verify")
        archive = os.path.join(paths["root"], name + ".part")
        try:
            sha = hashlib.sha256()
            with urllib.request.urlopen(asset["browser_download_url"], timeout=timeout, context=ctx) as r, open(archive, "wb") as out:
                for chunk in iter(lambda: r.read(1 << 16), b""):
                    sha.update(chunk)
                    out.write(chunk)
            if sha.hexdigest() != expected:
                raise RuntimeError("downloaded gitleaks failed sha256 verification")
            # Final archive name keeps the .zip/.tar.gz suffix the extractor dispatches on.
            final_archive = os.path.join(paths["root"], name)
            os.replace(archive, final_archive)
            new_bin = paths["bin"] + ".new"
            _extract_gitleaks_binary(final_archive, os.path.basename(paths["bin"]), new_bin)
            os.replace(new_bin, paths["bin"])  # atomic swap: a commit running right now keeps the old binary
            os.remove(final_archive)
        finally:
            if os.path.exists(archive):
                os.remove(archive)
        with open(paths["version"], "w", encoding="utf-8") as f:
            f.write(latest)
        return ("ok", latest, "updated" if installed else "installed")
    except Exception as e:  # network down, API change, disk error...
        if installed:
            return ("ok", installed, None)
        return ("error", str(e), None)


# ----------------------------------------------------------------------
# In-app auto-update: the packaged app checks GitHub's latest release once
# per start and offers to download and replace itself when there's a newer
# version. Source runs never update (nothing reliable to replace), and
# GITMULTIPROFILE_DISABLE_UPDATER=1 disables the whole thing (kill switch).
# Integrity: sha256 of the download vs the digest GitHub reports for the
# asset (same model as the gitleaks updater). Signature verification over
# ssh-keygen is planned on top (see PLAN_RELEASES_UPDATE_GITLEAKS.md).
# ----------------------------------------------------------------------

APP_REPO_SLUG = "hitokiri/git-multi-profile-management"
APP_REPO_API = f"https://api.github.com/repos/{APP_REPO_SLUG}/releases/latest"
APP_RELEASES_PAGE = f"https://github.com/{APP_REPO_SLUG}/releases/latest"
UPDATE_KILL_SWITCH_ENV = "GITMULTIPROFILE_DISABLE_UPDATER"


def updater_enabled():
    """Only packaged apps can replace themselves; the kill switch turns everything off."""
    return bool(getattr(sys, "frozen", False)) and os.environ.get(UPDATE_KILL_SWITCH_ENV) != "1"


def version_tuple(version):
    """'v1.2.10' -> (1, 2, 10). Raises ValueError on anything but dotted numbers (callers: stay silent)."""
    return tuple(int(p) for p in version.strip().lstrip("vV").split("."))


def update_asset_suffix(system=None):
    system = system or sys.platform
    return {"darwin": ".dmg", "win32": ".exe"}.get(system, ".AppImage")


def pick_update_asset(release, system=None):
    """The latest release's asset built for this OS, or None when the release has none."""
    suffix = update_asset_suffix(system)
    return next((a for a in release.get("assets", []) if a["name"].endswith(suffix)), None)


def update_install_info():
    """(kind, dest) for replacing this install, or (None, None) when the location can't be
    identified (a renamed plain binary on Linux instead of a real AppImage, for example).
    macOS: onedir bundle <name>.app/Contents/MacOS/<name> -> the .app directory.
    Windows: the .exe itself (rename-swap works while it runs).
    Linux: $APPIMAGE when the real AppImage runtime is used; otherwise the single file the
    app was launched from. The release .AppImage is a plain onefile binary, and Linux lets
    rename() over a running executable (the process keeps executing the old inode), so a
    single-file install is replaceable in place just like an AppImage."""
    if sys.platform == "darwin":
        exe = os.path.realpath(sys.executable)
        bundle = os.path.dirname(os.path.dirname(os.path.dirname(exe)))
        if os.path.basename(bundle).endswith(".app"):
            return ("macos_app", bundle)
        return (None, None)
    if sys.platform == "win32":
        return ("windows_exe", os.path.realpath(sys.executable))
    appimage = os.environ.get("APPIMAGE")
    if appimage:
        return ("appimage", appimage)
    # Plain single-file install. argv[0] (resolved) is the file the user launched - a onefile
    # PyInstaller binary keeps the original path there even while running from its _MEI*
    # extraction dir (verified with a probe build), so it names the file an update must
    # replace. sys.executable is the fallback for odd launch paths (PATH lookup). Gated on
    # frozen so running from source never mistakes the interpreter for an installation.
    if getattr(sys, "frozen", False):
        for cand in (sys.argv[0] if sys.argv else "", sys.executable):
            cand = os.path.realpath(cand) if cand else ""
            if cand and "_MEI" not in cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                return ("linux_binary", cand)
    return (None, None)


def _folder_writable(folder):
    """True when a file can be created and deleted in folder. A real probe on purpose:
    os.access(W_OK) on Windows only reports the read-only attribute and ignores ACLs, so
    a Program Files install would pass a naive check and then fail the rename-swap."""
    probe = os.path.join(folder, ".gmpssh-write-probe")
    try:
        with open(probe, "wb"):
            pass
        os.remove(probe)
        return True
    except OSError:
        return False


def update_dest_writable(kind, dest):
    """Can the swap land? Every kind replaces a file or directory in place, which needs
    write access on the FOLDER that holds it - not on the item itself."""
    if not dest:
        return False
    if kind == "macos_app":
        return os.access(os.path.dirname(dest), os.W_OK)  # POSIX-exact; <name>.app.new lands next to the bundle
    return _folder_writable(os.path.dirname(dest) or ".")  # appimage / linux_binary / windows_exe


def download_update(asset, dest, timeout=60, progress=None):
    """Streams the release asset to dest, verifying its sha256 against the digest GitHub
    reports for it. Optional progress(pct: int 0-100). A failed download leaves a partial
    file at dest for the caller to delete."""
    import hashlib
    import urllib.request
    expected = (asset.get("digest") or "").removeprefix("sha256:")
    if not expected:
        raise RuntimeError("release asset has no sha256 digest to verify")
    total = asset.get("size") or 0
    sha = hashlib.sha256()
    done = 0
    with urllib.request.urlopen(asset["browser_download_url"], timeout=timeout, context=_https_context()) as r, open(dest, "wb") as out:
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            sha.update(chunk)
            out.write(chunk)
            done += len(chunk)
            if progress and total:
                progress(min(99, done * 100 // total))
    if sha.hexdigest() != expected:
        raise RuntimeError("downloaded update failed sha256 verification")


def _install_update_macos(dmg_path, bundle):
    """Replaces the .app bundle from a downloaded DMG: attach -> ditto into <bundle>.new ->
    detach -> directory rename-swap. ditto (not zipfile) because it preserves symlinks and
    permissions; a failed swap restores the old bundle (never leaves the install broken)."""
    import tempfile
    mount = tempfile.mkdtemp(prefix="gmpssh-dmg-")
    try:
        subprocess.run(["hdiutil", "attach", dmg_path, "-nobrowse", "-readonly", "-mountpoint", mount],
                       check=True, capture_output=True, text=True)
        try:
            apps = [os.path.join(mount, n) for n in os.listdir(mount) if n.endswith(".app")]
            if len(apps) != 1:
                raise RuntimeError(f"expected exactly one .app in the DMG, found {len(apps)}")
            new = bundle + ".new"
            if os.path.exists(new):
                shutil.rmtree(new)
            subprocess.run(["ditto", apps[0], new], check=True, capture_output=True, text=True)
        finally:
            subprocess.run(["hdiutil", "detach", mount, "-quiet"], capture_output=True)
        old = bundle + ".old"
        if os.path.exists(old):
            shutil.rmtree(old)
        os.rename(bundle, old)
        try:
            os.rename(new, bundle)
        except OSError:
            os.rename(old, bundle)  # restore: never leave the install broken
            raise
        shutil.rmtree(old, ignore_errors=True)  # best effort; next start cleans it up if still busy
    finally:
        shutil.rmtree(mount, ignore_errors=True)


def _install_update_windows(exe, downloaded):
    """Rename-swap: Windows allows renaming a running .exe. The old file stays as .old and
    is removed at the next start (cleanup_old_installs)."""
    old = exe + ".old"
    if os.path.exists(old):
        os.remove(old)
    os.rename(exe, old)
    try:
        os.rename(downloaded, exe)
    except OSError:
        os.rename(old, exe)  # restore
        raise


def cleanup_old_installs():
    """Best-effort removal of the <dest>.old left by a previous in-app update."""
    _kind, dest = update_install_info()
    if not dest:
        return
    old = dest + ".old"
    if os.path.isdir(old):
        shutil.rmtree(old, ignore_errors=True)
    elif os.path.exists(old):
        try:
            os.remove(old)
        except OSError:
            pass


def relaunch_app():
    """Starts the (just replaced) app; the caller then quits the old process.
    PYINSTALLER_RESET_ENVIRONMENT keeps the new process from inheriting this one's _MEI*/_PYI* vars."""
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    _kind, dest = update_install_info()
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-n", dest], start_new_session=True, env=env)
    else:
        subprocess.Popen([dest], start_new_session=True, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class UI:
    """Design tokens: single source of truth for colors, spacing and type scale,
    so a look-and-feel change happens in one place instead of N scattered literals.

    Status/text colors are (light, dark) tuples on purpose: a flat hex string is
    always wrong in one of the two appearance modes (e.g. the old flat "gray" help
    text read almost illegible in dark mode). Button fills (DANGER_*, CAUTION_*)
    stay flat hex intentionally - a destructive action should look the same
    regardless of theme, that's the whole point of the color-coding.
    """

    SUCCESS = ("#2e7d32", "#81c784")
    ERROR = ("#a83232", "#ef9a9a")
    WARNING = ("#8a6d00", "#e0c060")
    MUTED = ("gray35", "gray65")
    # Backgrounds for the notice bar under the header
    NOTICE_WARN_BG = ("#FFF4D6", "#3A3220")
    NOTICE_OK_BG = ("#E3F5E6", "#1F3324")

    DANGER_BG = "#a83232"
    DANGER_HOVER = "#802424"
    CAUTION_BG = "#7a5c00"
    CAUTION_HOVER = "#5c4500"
    NEUTRAL_BTN = "gray"

    PAD_S = 5
    PAD_M = 10
    PAD_L = 15

    # Type scale (px). SIZE_HELP was 9-10 in several spots - below a comfortable
    # reading size for secondary text; raised to a shared, legible minimum.
    SIZE_HELP = 11
    SIZE_BODY = 12
    SIZE_LABEL_SM = 13
    SIZE_SECTION = 14
    SIZE_LG = 15
    SIZE_XL = 18
    SIZE_HEADER = 22


I18N = {
    "es": {
        "window_title": "Git Multi-Profile & SSH Automator",
        "header_title": "⚡ Git Multi-Profile & SSH Suite",
        "console_ready": "--- Consola del sistema lista para automatizar ---",
        "console_hide": "▾ Ocultar consola",
        "console_show": "▸ Mostrar consola",
        "console_show_unread": "▸ Mostrar consola ({count} mensajes nuevos)",
        "theme_light": "Claro",
        "theme_dark": "Oscuro",
        "theme_system": "Auto",

        "tab_create": "➕ Crear Perfil",
        "tab_list": "📋 Perfiles Configurados",
        "tab_clone": "📥 Clonar Repo",

        "other_provider_label": "Otro (manual)",
        "default_clone_example": "git clone git@{host}:usuario/repositorio.git",
        "azure_clone_example": "git clone git@{host}:v3/Organizacion/Proyecto/Repositorio",
        "default_test_note": "Si NO ves un error de 'Permission denied (publickey)', la llave fue aceptada.",
        "provider_note_github": "Si ves 'Hi <usuario>! You've successfully authenticated...', quedó listo.",
        "provider_note_gitlab": "Si ves 'Welcome to GitLab, @<usuario>!', quedó listo.",
        "provider_note_bitbucket": "Bitbucket no da una shell interactiva por SSH: si ves 'authenticated via ssh key' o 'logged in as', quedó listo (no es un error).",
        "provider_note_azure": "Azure DevOps no da una shell interactiva por SSH: si NO ves 'Permission denied (publickey)', tu llave fue aceptada (aunque la conexión se cierre igual).",

        # Section 1 - folder
        "section1_title": "1. Carpeta del Proyecto (será la carpeta final, no una base)",
        "section1_help": "Elige o crea la carpeta donde vivirán los repositorios de este perfil. Git detectará automáticamente todo lo que esté dentro y usará la configuración de este perfil.",
        "path_placeholder": "Elige o crea la carpeta final del proyecto",
        "browse_btn": "Examinar...",
        "new_folder_btn": "➕ Nueva",

        # Section 2 - profile data
        "section2_title": "2. Datos del Perfil (Git & SSH)",
        "section2_help": "Configura los datos que Git usará para los commits y la llave SSH para autenticación.",
        "profile_id_label": "ID de Perfil (= nombre de la organización):",
        "profile_id_placeholder": "nombre-organizacion",
        "profile_id_help": (
            "Debe coincidir con el usuario u organización del repo: en 'git@github.com:ESTO/repo.git' es ESTO; "
            "en Azure DevOps, la palabra después de 'v3/'. Así no se mezclan repos de distintas empresas."
        ),
        "git_name_label": "Nombre del Desarrollador (Git):",
        "git_name_placeholder": "Tu Nombre Completo",
        "git_email_label": "Email para este Perfil:",
        "git_email_placeholder": "tu-correo@empresa.com",
        "ssh_host_label": "Host SSH (alias, se sugiere automáticamente):",
        "ssh_host_placeholder": "github.com-trabajo",
        "provider_label": "Proveedor:",
        "real_host_label": "Proveedor Real (ej: github.com):",
        "real_host_placeholder": GITHUB_COM,
        "self_hosted_placeholder": "tu-dominio-self-hosted.com",
        "gen_ssh_checkbox": "Generar nueva llave SSH automáticamente",
        "key_type_help": "Se elige según el proveedor: Ed25519 para GitHub/GitLab/Bitbucket, RSA para Azure DevOps.",
        "advanced_show": "▸ Opciones avanzadas (alias SSH, host real, llave)",
        "advanced_hide": "▾ Ocultar opciones avanzadas",
        "run_btn": "Crear perfil y configurar",

        # Create confirmation dialog
        "confirm_dialog_title": "Confirmar creación de perfil",
        "confirm_review_title": "Revisa los datos antes de crear el perfil",
        "summary_profile_id": "ID de Perfil: {v}",
        "summary_folder": "Carpeta: {v}",
        "summary_name": "Nombre: {v}",
        "summary_email": "Email: {v}",
        "summary_provider": "Proveedor: {v}",
        "summary_ssh_alias": "Host SSH (alias): {v}",
        "summary_real_provider": "Proveedor Real: {v}",
        "summary_gen_ssh": "Generar llave SSH nueva: {v}",
        "secret_scan_included": "🛡 Incluye protección contra secretos (gitleaks): se bloquean commits con llaves o tokens.",
        "summary_secret_scan": "Protección de secretos (gitleaks): incluida",
        "log_secret_scan_on": "Protección de secretos activada: los commits en esta carpeta se revisan con gitleaks (local).",
        "log_secret_scan_toggled_on": "Protección de secretos activada para '{id}'.",
        "log_secret_scan_error": "No se pudo activar la protección de secretos: {e}",
        "log_gitleaks_ready": "gitleaks {version} listo (protección de secretos, 100% local).",
        "log_gitleaks_error": "gitleaks no disponible todavía ({e}). Los commits no se bloquean hasta que se instale; se reintenta al abrir la app.",
        "gitleaks_badge_checking": "🛡 gitleaks…",
        "gitleaks_badge_ok": "🛡 gitleaks {version}",
        "gitleaks_badge_error": "🛡 sin gitleaks",
        "card_secret_scan_on": "🛡  Protección de secretos: activa",
        "card_secret_scan_missing": "🛡  Sin protección de secretos (perfil anterior)",
        "card_secret_scan_enable": "Activar",
        "secret_scan_notice": "🛡 {count} perfil(es) sin protección contra secretos. Sus repos pueden recibir commits con llaves o tokens.",
        "secret_scan_enable_all": "Activar en todos",
        "notice_gitleaks_installed": "🛡 Protección de secretos lista: se instaló gitleaks {version}. Los commits en tus perfiles se revisan en tu equipo.",
        "notice_gitleaks_updated": "🛡 gitleaks se actualizó a la versión {version}.",
        "notice_gitleaks_error": "⚠ No se pudo instalar gitleaks (¿sin internet?). Los commits NO se revisan hasta que se instale.",
        "notice_retry": "Reintentar",
        "update_notice_available": "⬆ Nueva versión {version} disponible (tienes la {current}).",
        "update_notice_manual": "⬆ Nueva versión {version} disponible. No se puede instalar desde la app en este formato; descarga el instalador a mano.",
        "update_notice_downloading": "⬆ Descargando la versión {version}… {pct}%",
        "update_notice_installing": "⬆ Instalando la versión {version}… la app se relanzará.",
        "update_notice_error": "⚠ No se pudo actualizar: {e}",
        "update_now": "Descargar y reiniciar",
        "update_later": "Después",
        "update_manual_open": "Abrir página de descargas",
        "update_manual_download": "Descargar instalador",
        "log_update_available": "Nueva versión {version} disponible (actual: {current}).",
        "log_update_manual": "Nueva versión {version} disponible, pero la carpeta de instalación no es escribible: usa la descarga manual.",
        "log_update_installed": "Actualización {version} instalada; se relanzará la app.",
        "log_update_error": "No se pudo actualizar: {e}",
        "yes": "Sí",
        "no": "No",
        "confirm_hint": "Nada se ha guardado todavía. Si algo está mal, presiona Cancelar y corrige el formulario.",
        "confirm_save_btn": "💾 Guardar y Crear Perfil",
        "cancel_btn": "Cancelar",

        "incomplete_fields_title": "Campos Incompletos",
        "incomplete_fields_msg": "Por favor llena todos los campos de configuración.",
        "error_title": "Error",
        "error_unexpected": "Ocurrió un error inesperado:\n{e}",

        # create_profile logs
        "log_start": "Iniciando flujo para el perfil: '{profile_id}'",
        "log_folder_ready": "Carpeta creada/verificada: {target_dir}",
        "log_gitconfig_written": "Configuración Git local escrita en {path}",
        "log_already_mapped": "El perfil ya se encuentra mapeado en tu ~/.gitconfig global.",
        "log_include_added": "Se agregó la redirección 'includeIf' a tu ~/.gitconfig global.",
        "log_gitconfig_repaired": "Se repararon {count} entrada(s) 'includeIf' con barras invertidas en tu ~/.gitconfig (git fallaba con 'bad config line').",
        "log_ssh_key_skip": "La llave SSH {name} ya existe. Saltando generación para no sobreescribir.",
        "log_ssh_generating": "Generando nueva llave SSH {type} para {email}...",
        "log_ssh_created": "Llave SSH creada en: {path}",
        "log_host_registered": "El Host SSH '{host}' ya está registrado en tu ~/.ssh/config.",
        "log_ssh_mapping_saved": "Mapeo de hosts guardado en ~/.ssh/config.",
        "log_process_success": "✅ ¡PROCESO DE AUTOMATIZACIÓN COMPLETADO CON ÉXITO!",
        "log_process_error": "ERROR DURANTE EL PROCESO: {e}",
        "no_ssh_key_generated": "Llave SSH no generada",

        # list tab
        "list_title": "Perfiles detectados en ~/.gitconfig y ~/.ssh/config",
        "refresh_btn": "🔄 Refrescar",
        "list_empty": "No hay perfiles configurados todavía.",
        "list_empty_hint": "Crea tu primer perfil: la app genera la llave SSH y configura Git por ti.\nDespués podrás clonar repos desde la pestaña 'Clonar Repo'.",
        "list_empty_btn": "+ Crear primer perfil",
        "list_no_name": "Sin nombre",
        "list_no_email": "sin email",
        "list_ssh_host_line": "🔑 Host SSH: {host} → {real_host}",
        "delete_row_btn": "🗑️ Eliminar",
        "edit_row_btn": "✏️ Editar",

        # orphan ssh key cleanup
        "orphan_clean_btn": "🧹 Limpiar huérfanos",
        "orphan_scan_error_title": "Error al escanear",
        "orphan_scan_error_msg": "No se pudo escanear ~/.ssh en busca de llaves huérfanas:\n{e}",
        "orphan_none_title": "Sin huérfanos",
        "orphan_none_msg": "No se encontró configuración SSH huérfana.",
        "orphan_dialog_title": "Configuración SSH huérfana",
        "orphan_warn": "Estos bloques 'Host' de ~/.ssh/config y/o llaves de ~/.ssh ya no corresponden a ningún perfil configurado en ~/.gitconfig (perfiles eliminados sin marcar 'borrar también la llave SSH', o cuyo includeIf se quitó a mano). Se eliminará el bloque de config (si aplica) y sus archivos de llave.",
        "orphan_item_no_pub": " (sin archivo .pub)",
        "orphan_confirm_btn": "🗑️ Eliminar seleccionadas",
        "orphan_none_selected_title": "Nada seleccionado",
        "orphan_none_selected_msg": "Selecciona al menos una llave para eliminar.",
        "orphan_delete_error_title": "Error al eliminar",
        "orphan_delete_error_msg": "No se pudo eliminar {name}:\n{e}",
        "orphan_done_title": "Huérfanos eliminados",
        "orphan_done_msg": "Se eliminaron {n} llave(s) huérfana(s).",
        "log_orphan_removed": "🧹 Llave huérfana eliminada: {name}",

        # edit dialog
        "edit_dialog_title": "Editar perfil: {id}",
        "edit_profile_label": "Perfil: {id}",
        "edit_folder_label": "Carpeta: {dir}",
        "edit_name_label": "Nombre del Desarrollador:",
        "edit_email_label": "Email:",
        "edit_ssh_host_label": "Host SSH (alias):",
        "edit_real_host_label": "Proveedor Real:",
        "edit_no_ssh_placeholder": "(sin SSH configurado)",
        "edit_incomplete_title": "Campos incompletos",
        "edit_incomplete_msg": "Nombre y email son obligatorios.",
        "edit_save_error_msg": "No se pudo guardar el perfil:\n{e}",
        "edit_save_btn": "💾 Guardar Cambios",
        "edit_updated_title": "Perfil actualizado",
        "edit_updated_msg": "El perfil '{id}' se actualizó correctamente.",

        # edit dialog - key rotation
        "edit_key_type_label": "Tipo de llave SSH:",
        "edit_rotate_key_btn": "🔁 Rotar / Regenerar Llave",
        "edit_rotate_hint": "Genera una llave nueva con el tipo elegido y actualiza ~/.ssh/config automáticamente. La llave anterior deja de funcionar: deberás agregar la nueva clave pública en tu proveedor Git.",
        "edit_rotate_no_key_msg": "Este perfil no tiene una llave SSH configurada para rotar.",
        "edit_rotate_confirm_title": "Confirmar rotación de llave",
        "edit_rotate_confirm_msg": "¿Rotar la llave SSH del perfil '{id}' a tipo {type}?\n\nLa llave actual quedará inválida hasta que agregues la nueva clave pública en tu proveedor Git.",
        "edit_rotate_error_msg": "No se pudo rotar la llave SSH:\n{e}",
        "edit_copy_pubkey_btn": "📋 Copiar Llave Pública",
        "edit_copy_pubkey_error_msg": "No se pudo leer la llave pública:\n{e}",
        "edit_rotate_ssh_block_not_found": "no se encontró el bloque SSH esperado en ~/.ssh/config",
        "edit_rotate_done_title": "Llave rotada",
        "edit_rotate_done_msg": "La llave SSH del perfil '{id}' fue rotada correctamente. Copia la nueva clave pública y agrégala en tu proveedor Git.",

        # save_profile_edit logs
        "log_edit_git_updated": "Perfil '{id}': datos de Git actualizados en {path}.",
        "log_edit_ssh_updated": "Perfil '{id}': mapeo SSH actualizado ({host} → {real_host}).",
        "log_edit_ssh_not_found": "Perfil '{id}': no se encontró el bloque SSH esperado en ~/.ssh/config, no se modificó.",
        "log_edit_pubkey_copied": "Perfil '{id}': llave pública SSH copiada al portapapeles.",

        # rotate_ssh_key logs
        "log_rotate_error": "ERROR AL ROTAR LA LLAVE DEL PERFIL '{id}': {e}",
        "log_rotate_done": "Perfil '{id}': llave SSH rotada a {type} en {path}.",

        # delete dialog
        "delete_dialog_title": "Eliminar perfil: {id}",
        "delete_warn": "⚠️ Vas a eliminar la configuración del perfil '{id}'",
        "delete_will_remove": "Esto eliminará:",
        "delete_item_includeif": "• La entrada 'includeIf' en ~/.gitconfig",
        "delete_item_file": "• El archivo {path}",
        "delete_item_ssh_block": "• El bloque 'Host {host}' en ~/.ssh/config",
        "delete_keep_folder": "La carpeta del proyecto ({dir}) NO se eliminará ni se tocará su contenido.",
        "delete_key_checkbox": "También borrar la llave SSH del disco ({name} y .pub) — irreversible",
        "delete_error_msg": "No se pudo eliminar el perfil:\n{e}",
        "delete_confirm_btn": "🗑️ Eliminar Definitivamente",
        "delete_done_title": "Perfil eliminado",
        "delete_done_msg": "El perfil '{id}' fue eliminado correctamente.",

        # delete_profile logs
        "log_del_removed_file": "Perfil '{id}': eliminado {path}.",
        "log_del_includeif_removed": "Perfil '{id}': redirección 'includeIf' eliminada de ~/.gitconfig.",
        "log_del_includeif_not_found": "Perfil '{id}': no se encontró la redirección esperada en ~/.gitconfig, no se modificó.",
        "log_del_ssh_removed": "Perfil '{id}': bloque eliminado de ~/.ssh/config.",
        "log_del_ssh_not_found": "Perfil '{id}': no se encontró el bloque SSH esperado, no se modificó ~/.ssh/config.",
        "log_del_key_removed": "Perfil '{id}': llave SSH eliminada del disco.",
        "log_del_done": "Perfil '{id}' eliminado. La carpeta del proyecto no fue modificada.",

        # clone tab
        "clone_title": "Clonar un repositorio dentro de la carpeta de un perfil",
        "clone_profile_label": "Perfil a usar:",
        "clone_no_profiles_option": "(sin perfiles)",
        "clone_no_profiles_create_first": "(sin perfiles, crea uno primero)",
        "clone_url_label": "URL SSH del repo (botón 'Clone' → SSH del proveedor):",
        "clone_url_placeholder": "git@github.com:usuario/repositorio.git",
        "clone_status_initial": "Selecciona un perfil y pega la URL SSH del repositorio.",
        "clone_btn": "📥 Clonar Repositorio",
        "clone_status_no_profiles": "Crea un perfil primero en la pestaña 'Crear Perfil'.",
        "clone_status_no_ssh": "El perfil '{id}' no tiene configuración SSH (no se generó llave al crearlo). No se puede clonar con este perfil.",
        "clone_status_no_url": "Pega la URL SSH del repositorio.",
        "clone_status_invalid_url": "Esa URL no parece una URL SSH válida (debe verse como 'git@host:usuario/repo.git').",
        "clone_status_host_mismatch": "❌ Este repositorio es de '{host}', pero el perfil '{id}' está configurado para '{real_host}'. Elige el perfil correcto o corrige la URL.",
        "clone_status_org_mismatch": "❌ Este repositorio pertenece a la organización '{org}', pero el perfil '{id}' es para la organización '{id}'. El ID de perfil debe ser igual a la organización del repositorio (así se evita clonar repos de otra empresa en la carpeta equivocada).",
        "clone_status_ok": "✅ Coincide. Se clonará con el alias '{alias}' en:\n{dest}",
        "log_clone_start": "Clonando en '{dir}' usando el perfil '{id}'...",
        "log_clone_cmd": "Comando: git clone {url}",
        "log_clone_ok": "✅ Repositorio clonado correctamente en {dir}",
        "log_clone_error": "ERROR AL CLONAR: {e}",
        "git_clone_failed": "git clone falló",

        # clone progress / result
        "clone_btn_cancel": "✖ Cancelar clonado",
        "clone_phase_starting": "Conectando con {host}...",
        "clone_phase_counting": "Contando objetos... {pct}%",
        "clone_phase_compressing": "Comprimiendo objetos... {pct}%",
        "clone_phase_receiving": "Recibiendo objetos {pct}%{extra}",
        "clone_phase_resolving": "Resolviendo deltas {pct}%",
        "clone_phase_checkout": "Escribiendo archivos {pct}%",
        "clone_phase_cancelling": "Cancelando...",
        "clone_status_busy": "⏳ Clonando '{repo}'. Puedes cancelar en cualquier momento.",
        "clone_result_ok_title": "✅ Repositorio clonado",
        "clone_result_err_title": "❌ No se pudo clonar",
        "clone_result_cancel_title": "⚠ Clonado cancelado",
        "clone_result_cancel_msg": "Se canceló el clonado y se borró la carpeta parcial.",
        "clone_open_folder_btn": "📂 Abrir carpeta",
        "clone_copy_path_btn": "📋 Copiar ruta",
        "clone_another_btn": "➕ Clonar otro",
        "clone_details_show_btn": "▸ Ver detalle técnico",
        "clone_details_hide_btn": "▾ Ocultar detalle técnico",
        "clone_path_copied": "Ruta copiada al portapapeles.",
        # pre-flight checks
        "clone_err_no_git": "No se encontró el comando 'git' en el PATH. Instala Git y vuelve a intentarlo.",
        "clone_err_dir_not_writable": "No se puede escribir en la carpeta del perfil:\n{dir}",
        "clone_err_dest_exists": "Ya existe una carpeta con ese nombre:\n{dest}\nRenómbrala, bórrala o clona en otro perfil.",
        "clone_err_key_missing": "La llave SSH del perfil no está en el disco:\n{path}\nRegenérala desde la pestaña 'Mis Perfiles' (Editar → rotar llave).",
        # friendly error hints
        "clone_err_publickey": "El servidor rechazó la llave SSH. Revisa que la llave pública del perfil esté añadida en el proveedor, y que no tenga passphrase (esta app no puede pedirla al clonar).",
        "clone_err_repo_not_found": "El repositorio no existe o esta cuenta no tiene acceso. Revisa la URL y los permisos de la cuenta del perfil.",
        "clone_err_host_key": "La huella del servidor cambió o no coincide. Revisa '~/.ssh/known_hosts' antes de continuar (puede ser un problema de seguridad real).",
        "clone_err_network": "No se pudo conectar con el servidor. Revisa tu conexión de red y el host del alias SSH en '~/.ssh/config'.",
        "clone_err_dest_exists_git": "La carpeta de destino ya existe y no está vacía. Bórrala o usa otro nombre.",
        "clone_err_unknown": "git clone falló. Revisa el detalle técnico para más información.",
        "log_clone_cancelled": "⚠ Clonado cancelado por el usuario.",
        "log_clone_partial_removed": "Carpeta parcial eliminada: {dest}",
        "log_open_folder_error": "No se pudo abrir el explorador de archivos: {e}",

        # new folder flow
        "new_folder_dialog_title": "Elige dónde crear la nueva carpeta",
        "new_folder_prompt_title": "Nueva Carpeta",
        "new_folder_prompt_msg": "Nombre de la nueva carpeta del proyecto:",
        "folder_exists_title": "La carpeta ya existe",
        "folder_exists_msg": "Ya existe una carpeta en:\n{path}\nElige otro nombre o selecciónala con 'Examinar...'.",
        "folder_error_msg": "No se pudo crear la carpeta:\n{e}",
        "log_folder_created": "Carpeta creada: {path}",

        # usage guide
        "guide_header": "📌 CÓMO FUNCIONA EL PERFIL '{profile_id}'\n",
        "guide_intro": (
            "Cualquier repo dentro de:\n"
            "    {target_dir}\n"
            "usará automáticamente el nombre/email y la llave SSH de este perfil, "
            "pero SOLO si el remoto usa el alias '{ssh_host}' (no '{real_host}' directamente).\n\n"
        ),
        "guide_clone": (
            "1) CLONAR UN REPO NUEVO\n"
            "   {clone_example}\n"
            "   Usa siempre el alias '{ssh_host}' en la URL — así Git elige la llave SSH correcta.\n\n"
        ),
        "guide_pushpull": (
            "2) PUSH / PULL\n"
            "   No necesitas nada extra: 'git push' y 'git pull' funcionan igual que siempre, "
            "porque el remoto del repo ya apunta al alias '{ssh_host}'.\n\n"
        ),
        "guide_existing": (
            "3) SI YA TENÍAS UN REPO CLONADO CON LA URL NORMAL (con '{real_host}')\n"
            "   Actualiza su remoto para que use este perfil:\n"
            "     git remote set-url origin git@{ssh_host}:<la-misma-ruta-que-tenía-después-de-los-':'>\n"
            "     git remote -v   (para confirmar el cambio)\n\n"
        ),
        "guide_test": (
            "4) PROBAR LA CONEXIÓN SSH\n"
            "   ssh -T git@{ssh_host}\n"
            "   {test_note}"
        ),

        # ssh copier dialog
        "copier_dialog_title": "Configuración Completada con Éxito",
        "copier_header": "🎉 ¡Perfil configurado y listo!",
        "copier_key_label": "Copia esta clave pública y agrégala a tu cuenta de {provider}:",
        "copier_copy_btn": "Copiar Clave SSH",
        "copier_copied_title": "Copiado",
        "copier_copied_msg": "¡Clave SSH copiada al portapapeles!",
        "copier_guide_label": "Guía de uso para este perfil:",
        "copier_close_btn": "Cerrar",

        # import/export
        "export_profile_btn": "📤 Exportar",
        "export_all_btn": "📥 Importar Todo",
        "export_dialog_title": "Exportar perfil: {id}",
        "export_single_title": "Exportar perfil individual",
        "export_all_title": "Importar todos los perfiles",
        "export_success": "Perfil exportado correctamente",
        "export_all_success": "{n} perfil(es) exportado(s)",
        "import_select_title": "Seleccionar archivo de importación",
        "import_success": "{n} perfil(es) importado(s)",
        "import_conflict_title": "Conflicto de perfiles",
        "import_conflict_msg": "Los siguientes perfiles ya existen: {ids}. ¿Sobrescribir?",
        "import_invalid_format": "El archivo no tiene un formato JSON válido",
        "import_version_unsupported": "Versión no soportada: {v}",
        "import_overwrite_checkbox": "Sobrescribir perfiles existentes",
        "import_confirmed_title": "Confirmar importación",
        "import_confirmed_msg": "Se van a importar {n} perfil(es):\n\n{profiles}\n\nSe creará la configuración Git y SSH en tu máquina.",
        "import_error_title": "Error al importar",
        "import_error_msg": "Ocurrió un error durante la importación:\n{e}",
    },
    "en": {
        "window_title": "Git Multi-Profile & SSH Automator",
        "header_title": "⚡ Git Multi-Profile & SSH Suite",
        "console_ready": "--- System console ready to automate ---",
        "console_hide": "▾ Hide console",
        "console_show": "▸ Show console",
        "console_show_unread": "▸ Show console ({count} new messages)",
        "theme_light": "Light",
        "theme_dark": "Dark",
        "theme_system": "Auto",

        "tab_create": "➕ Create Profile",
        "tab_list": "📋 Configured Profiles",
        "tab_clone": "📥 Clone Repo",

        "other_provider_label": "Other (manual)",
        "default_clone_example": "git clone git@{host}:user/repository.git",
        "azure_clone_example": "git clone git@{host}:v3/Organization/Project/Repository",
        "default_test_note": "If you do NOT see a 'Permission denied (publickey)' error, the key was accepted.",
        "provider_note_github": "If you see 'Hi <user>! You've successfully authenticated...', you're all set.",
        "provider_note_gitlab": "If you see 'Welcome to GitLab, @<user>!', you're all set.",
        "provider_note_bitbucket": "Bitbucket doesn't give an interactive SSH shell: if you see 'authenticated via ssh key' or 'logged in as', you're all set (it's not an error).",
        "provider_note_azure": "Azure DevOps doesn't give an interactive SSH shell: if you do NOT see 'Permission denied (publickey)', your key was accepted (even though the connection still closes).",

        # Section 1 - folder
        "section1_title": "1. Project Folder (this will be the final folder, not a base)",
        "section1_help": "Choose or create the folder where repositories for this profile will live. Git will automatically detect everything inside and use this profile's configuration.",
        "path_placeholder": "Choose or create the final project folder",
        "browse_btn": "Browse...",
        "new_folder_btn": "➕ New",

        # Section 2 - profile data
        "section2_title": "2. Profile Data (Git & SSH)",
        "section2_help": "Configure the data that Git will use for commits and the SSH key for authentication.",
        "profile_id_label": "Profile ID (= organization name):",
        "profile_id_placeholder": "organization-name",
        "profile_id_help": (
            "Must match the repo's user or organization: in 'git@github.com:THIS/repo.git' it's THIS; "
            "on Azure DevOps, the word after 'v3/'. This keeps repos from different companies apart."
        ),
        "git_name_label": "Developer Name (Git):",
        "git_name_placeholder": "Your Full Name",
        "git_email_label": "Email for this Profile:",
        "git_email_placeholder": "your-email@company.com",
        "ssh_host_label": "SSH Host (alias, auto-suggested):",
        "ssh_host_placeholder": "github.com-work",
        "provider_label": "Provider:",
        "real_host_label": "Real Provider (e.g: github.com):",
        "real_host_placeholder": GITHUB_COM,
        "self_hosted_placeholder": "your-self-hosted-domain.com",
        "gen_ssh_checkbox": "Automatically generate a new SSH key",
        "key_type_help": "Picked from the provider: Ed25519 for GitHub/GitLab/Bitbucket, RSA for Azure DevOps.",
        "advanced_show": "▸ Advanced options (SSH alias, real host, key)",
        "advanced_hide": "▾ Hide advanced options",
        "run_btn": "Create profile & configure",

        # Create confirmation dialog
        "confirm_dialog_title": "Confirm profile creation",
        "confirm_review_title": "Review the data before creating the profile",
        "summary_profile_id": "Profile ID: {v}",
        "summary_folder": "Folder: {v}",
        "summary_name": "Name: {v}",
        "summary_email": "Email: {v}",
        "summary_provider": "Provider: {v}",
        "summary_ssh_alias": "SSH Host (alias): {v}",
        "summary_real_provider": "Real Provider: {v}",
        "summary_gen_ssh": "Generate new SSH key: {v}",
        "secret_scan_included": "🛡 Includes secret protection (gitleaks): commits with keys or tokens are blocked.",
        "summary_secret_scan": "Secret protection (gitleaks): included",
        "log_secret_scan_on": "Secret protection enabled: commits in this folder are checked with gitleaks (local).",
        "log_secret_scan_toggled_on": "Secret protection enabled for '{id}'.",
        "log_secret_scan_error": "Could not enable secret protection: {e}",
        "log_gitleaks_ready": "gitleaks {version} ready (secret protection, 100% local).",
        "log_gitleaks_error": "gitleaks not available yet ({e}). Commits aren't blocked until it's installed; retried when the app opens.",
        "gitleaks_badge_checking": "🛡 gitleaks…",
        "gitleaks_badge_ok": "🛡 gitleaks {version}",
        "gitleaks_badge_error": "🛡 no gitleaks",
        "card_secret_scan_on": "🛡  Secret protection: on",
        "card_secret_scan_missing": "🛡  No secret protection (older profile)",
        "card_secret_scan_enable": "Enable",
        "secret_scan_notice": "🛡 {count} profile(s) without secret protection. Their repos can receive commits with keys or tokens.",
        "secret_scan_enable_all": "Enable for all",
        "notice_gitleaks_installed": "🛡 Secret protection ready: gitleaks {version} was installed. Commits in your profiles are checked on your machine.",
        "notice_gitleaks_updated": "🛡 gitleaks was updated to version {version}.",
        "notice_gitleaks_error": "⚠ Couldn't install gitleaks (no internet?). Commits are NOT checked until it's installed.",
        "notice_retry": "Retry",
        "update_notice_available": "⬆ New version {version} available (you have {current}).",
        "update_notice_manual": "⬆ New version {version} available. The app can't install updates in this format; download the installer manually.",
        "update_notice_downloading": "⬆ Downloading version {version}… {pct}%",
        "update_notice_installing": "⬆ Installing version {version}… the app will relaunch.",
        "update_notice_error": "⚠ Update failed: {e}",
        "update_now": "Download and restart",
        "update_later": "Later",
        "update_manual_open": "Open download page",
        "update_manual_download": "Download installer",
        "log_update_available": "New version {version} available (current: {current}).",
        "log_update_manual": "New version {version} available, but the install folder is not writable: use the manual download.",
        "log_update_installed": "Update {version} installed; the app will relaunch.",
        "log_update_error": "Update failed: {e}",
        "yes": "Yes",
        "no": "No",
        "confirm_hint": "Nothing has been saved yet. If something is wrong, press Cancel and fix the form.",
        "confirm_save_btn": "💾 Save and Create Profile",
        "cancel_btn": "Cancel",

        "incomplete_fields_title": "Incomplete Fields",
        "incomplete_fields_msg": "Please fill in all the configuration fields.",
        "error_title": "Error",
        "error_unexpected": "An unexpected error occurred:\n{e}",

        # create_profile logs
        "log_start": "Starting flow for profile: '{profile_id}'",
        "log_folder_ready": "Folder created/verified: {target_dir}",
        "log_gitconfig_written": "Local Git config written to {path}",
        "log_already_mapped": "This profile is already mapped in your global ~/.gitconfig.",
        "log_include_added": "'includeIf' redirect added to your global ~/.gitconfig.",
        "log_gitconfig_repaired": "Repaired {count} 'includeIf' entry(ies) with backslashes in your ~/.gitconfig (git was failing with 'bad config line').",
        "log_ssh_key_skip": "SSH key {name} already exists. Skipping generation to avoid overwriting it.",
        "log_ssh_generating": "Generating new {type} SSH key for {email}...",
        "log_ssh_created": "SSH key created at: {path}",
        "log_host_registered": "SSH Host '{host}' is already registered in your ~/.ssh/config.",
        "log_ssh_mapping_saved": "Host mapping saved to ~/.ssh/config.",
        "log_process_success": "✅ AUTOMATION PROCESS COMPLETED SUCCESSFULLY!",
        "log_process_error": "ERROR DURING PROCESS: {e}",
        "no_ssh_key_generated": "SSH key not generated",

        # list tab
        "list_title": "Profiles detected in ~/.gitconfig and ~/.ssh/config",
        "refresh_btn": "🔄 Refresh",
        "list_empty": "No profiles configured yet.",
        "list_empty_hint": "Create your first profile: the app generates the SSH key and sets up Git for you.\nThen you can clone repos from the 'Clone Repo' tab.",
        "list_empty_btn": "+ Create first profile",
        "list_no_name": "No name",
        "list_no_email": "no email",
        "list_ssh_host_line": "🔑 SSH Host: {host} → {real_host}",
        "delete_row_btn": "🗑️ Delete",
        "edit_row_btn": "✏️ Edit",

        # orphan ssh key cleanup
        "orphan_clean_btn": "🧹 Clean orphans",
        "orphan_scan_error_title": "Scan error",
        "orphan_scan_error_msg": "Could not scan ~/.ssh for orphaned keys:\n{e}",
        "orphan_none_title": "No orphans",
        "orphan_none_msg": "No orphaned SSH configuration was found.",
        "orphan_dialog_title": "Orphaned SSH configuration",
        "orphan_warn": "These ~/.ssh/config 'Host' blocks and/or ~/.ssh keys no longer match any profile configured in ~/.gitconfig (profiles deleted without checking 'also delete the SSH key', or whose includeIf was removed by hand). The config block (if any) and its key files will be deleted.",
        "orphan_item_no_pub": " (no .pub file)",
        "orphan_confirm_btn": "🗑️ Delete selected",
        "orphan_none_selected_title": "Nothing selected",
        "orphan_none_selected_msg": "Select at least one key to delete.",
        "orphan_delete_error_title": "Delete error",
        "orphan_delete_error_msg": "Could not delete {name}:\n{e}",
        "orphan_done_title": "Orphans deleted",
        "orphan_done_msg": "Deleted {n} orphaned key(s).",
        "log_orphan_removed": "🧹 Orphaned key deleted: {name}",

        # edit dialog
        "edit_dialog_title": "Edit profile: {id}",
        "edit_profile_label": "Profile: {id}",
        "edit_folder_label": "Folder: {dir}",
        "edit_name_label": "Developer Name:",
        "edit_email_label": "Email:",
        "edit_ssh_host_label": "SSH Host (alias):",
        "edit_real_host_label": "Real Provider:",
        "edit_no_ssh_placeholder": "(no SSH configured)",
        "edit_incomplete_title": "Incomplete fields",
        "edit_incomplete_msg": "Name and email are required.",
        "edit_save_error_msg": "Could not save the profile:\n{e}",
        "edit_save_btn": "💾 Save Changes",
        "edit_updated_title": "Profile updated",
        "edit_updated_msg": "Profile '{id}' was updated successfully.",

        # edit dialog - key rotation
        "edit_key_type_label": "SSH key type:",
        "edit_rotate_key_btn": "🔁 Rotate / Regenerate Key",
        "edit_rotate_hint": "Generates a new key with the chosen type and updates ~/.ssh/config automatically. The old key stops working: you'll need to add the new public key to your Git provider.",
        "edit_rotate_no_key_msg": "This profile doesn't have an SSH key configured to rotate.",
        "edit_rotate_confirm_title": "Confirm key rotation",
        "edit_rotate_confirm_msg": "Rotate the SSH key for profile '{id}' to type {type}?\n\nThe current key will become invalid until you add the new public key to your Git provider.",
        "edit_rotate_error_msg": "Could not rotate the SSH key:\n{e}",
        "edit_copy_pubkey_btn": "📋 Copy Public Key",
        "edit_copy_pubkey_error_msg": "Could not read the public key:\n{e}",
        "edit_rotate_ssh_block_not_found": "expected SSH block not found in ~/.ssh/config",
        "edit_rotate_done_title": "Key rotated",
        "edit_rotate_done_msg": "The SSH key for profile '{id}' was rotated successfully. Copy the new public key and add it to your Git provider.",

        # save_profile_edit logs
        "log_edit_git_updated": "Profile '{id}': Git data updated in {path}.",
        "log_edit_ssh_updated": "Profile '{id}': SSH mapping updated ({host} → {real_host}).",
        "log_edit_ssh_not_found": "Profile '{id}': expected SSH block not found in ~/.ssh/config, nothing changed.",
        "log_edit_pubkey_copied": "Profile '{id}': SSH public key copied to clipboard.",

        # rotate_ssh_key logs
        "log_rotate_error": "ERROR ROTATING KEY FOR PROFILE '{id}': {e}",
        "log_rotate_done": "Profile '{id}': SSH key rotated to {type} at {path}.",

        # delete dialog
        "delete_dialog_title": "Delete profile: {id}",
        "delete_warn": "⚠️ You are about to delete the configuration for profile '{id}'",
        "delete_will_remove": "This will remove:",
        "delete_item_includeif": "• The 'includeIf' entry in ~/.gitconfig",
        "delete_item_file": "• The file {path}",
        "delete_item_ssh_block": "• The 'Host {host}' block in ~/.ssh/config",
        "delete_keep_folder": "The project folder ({dir}) will NOT be deleted, and its content will not be touched.",
        "delete_key_checkbox": "Also delete the SSH key from disk ({name} and .pub) — irreversible",
        "delete_error_msg": "Could not delete the profile:\n{e}",
        "delete_confirm_btn": "🗑️ Delete Permanently",
        "delete_done_title": "Profile deleted",
        "delete_done_msg": "Profile '{id}' was deleted successfully.",

        # delete_profile logs
        "log_del_removed_file": "Profile '{id}': removed {path}.",
        "log_del_includeif_removed": "Profile '{id}': 'includeIf' redirect removed from ~/.gitconfig.",
        "log_del_includeif_not_found": "Profile '{id}': expected redirect not found in ~/.gitconfig, nothing changed.",
        "log_del_ssh_removed": "Profile '{id}': block removed from ~/.ssh/config.",
        "log_del_ssh_not_found": "Profile '{id}': expected SSH block not found, ~/.ssh/config was not changed.",
        "log_del_key_removed": "Profile '{id}': SSH key removed from disk.",
        "log_del_done": "Profile '{id}' deleted. The project folder was not modified.",

        # clone tab
        "clone_title": "Clone a repository into a profile's folder",
        "clone_profile_label": "Profile to use:",
        "clone_no_profiles_option": "(no profiles)",
        "clone_no_profiles_create_first": "(no profiles, create one first)",
        "clone_url_label": "Repo SSH URL ('Clone' button → SSH from the provider):",
        "clone_url_placeholder": "git@github.com:user/repository.git",
        "clone_status_initial": "Select a profile and paste the repository's SSH URL.",
        "clone_btn": "📥 Clone Repository",
        "clone_status_no_profiles": "Create a profile first in the 'Create Profile' tab.",
        "clone_status_no_ssh": "Profile '{id}' has no SSH configuration (no key was generated when it was created). You can't clone with this profile.",
        "clone_status_no_url": "Paste the repository's SSH URL.",
        "clone_status_invalid_url": "That URL doesn't look like a valid SSH URL (it should look like 'git@host:user/repo.git').",
        "clone_status_host_mismatch": "❌ This repository is from '{host}', but profile '{id}' is configured for '{real_host}'. Pick the right profile or fix the URL.",
        "clone_status_org_mismatch": "❌ This repository belongs to organization '{org}', but profile '{id}' is for organization '{id}'. The profile ID must match the repository's organization (this prevents cloning another company's repos into the wrong folder).",
        "clone_status_ok": "✅ Match. It will be cloned with alias '{alias}' into:\n{dest}",
        "log_clone_start": "Cloning into '{dir}' using profile '{id}'...",
        "log_clone_cmd": "Command: git clone {url}",
        "log_clone_ok": "✅ Repository cloned successfully into {dir}",
        "log_clone_error": "CLONE ERROR: {e}",
        "git_clone_failed": "git clone failed",

        # clone progress / result
        "clone_btn_cancel": "✖ Cancel clone",
        "clone_phase_starting": "Connecting to {host}...",
        "clone_phase_counting": "Counting objects... {pct}%",
        "clone_phase_compressing": "Compressing objects... {pct}%",
        "clone_phase_receiving": "Receiving objects {pct}%{extra}",
        "clone_phase_resolving": "Resolving deltas {pct}%",
        "clone_phase_checkout": "Writing files {pct}%",
        "clone_phase_cancelling": "Cancelling...",
        "clone_status_busy": "⏳ Cloning '{repo}'. You can cancel at any time.",
        "clone_result_ok_title": "✅ Repository cloned",
        "clone_result_err_title": "❌ Clone failed",
        "clone_result_cancel_title": "⚠ Clone cancelled",
        "clone_result_cancel_msg": "The clone was cancelled and the partial folder was removed.",
        "clone_open_folder_btn": "📂 Open folder",
        "clone_copy_path_btn": "📋 Copy path",
        "clone_another_btn": "➕ Clone another",
        "clone_details_show_btn": "▸ Show technical details",
        "clone_details_hide_btn": "▾ Hide technical details",
        "clone_path_copied": "Path copied to clipboard.",
        # pre-flight checks
        "clone_err_no_git": "The 'git' command was not found in PATH. Install Git and try again.",
        "clone_err_dir_not_writable": "The profile folder is not writable:\n{dir}",
        "clone_err_dest_exists": "A folder with that name already exists:\n{dest}\nRename it, delete it, or clone into another profile.",
        "clone_err_key_missing": "The profile's SSH key is not on disk:\n{path}\nRegenerate it from the 'My Profiles' tab (Edit → rotate key).",
        # friendly error hints
        "clone_err_publickey": "The server rejected the SSH key. Check that the profile's public key is added at the provider, and that it has no passphrase (this app can't prompt for one while cloning).",
        "clone_err_repo_not_found": "The repository doesn't exist or this account has no access to it. Check the URL and the profile account's permissions.",
        "clone_err_host_key": "The server's host key changed or doesn't match. Check '~/.ssh/known_hosts' before continuing (this can be a real security issue).",
        "clone_err_network": "Could not reach the server. Check your network connection and the SSH alias host in '~/.ssh/config'.",
        "clone_err_dest_exists_git": "The destination folder already exists and is not empty. Delete it or use another name.",
        "clone_err_unknown": "git clone failed. Check the technical details for more information.",
        "log_clone_cancelled": "⚠ Clone cancelled by the user.",
        "log_clone_partial_removed": "Partial folder removed: {dest}",
        "log_open_folder_error": "Could not open the file manager: {e}",

        # new folder flow
        "new_folder_dialog_title": "Choose where to create the new folder",
        "new_folder_prompt_title": "New Folder",
        "new_folder_prompt_msg": "Name of the new project folder:",
        "folder_exists_title": "The folder already exists",
        "folder_exists_msg": "A folder already exists at:\n{path}\nChoose another name or select it with 'Browse...'.",
        "folder_error_msg": "Could not create the folder:\n{e}",
        "log_folder_created": "Folder created: {path}",

        # usage guide
        "guide_header": "📌 HOW PROFILE '{profile_id}' WORKS\n",
        "guide_intro": (
            "Any repo inside:\n"
            "    {target_dir}\n"
            "will automatically use this profile's name/email and SSH key, "
            "but ONLY if the remote uses the alias '{ssh_host}' (not '{real_host}' directly).\n\n"
        ),
        "guide_clone": (
            "1) CLONE A NEW REPO\n"
            "   {clone_example}\n"
            "   Always use the alias '{ssh_host}' in the URL — this is how Git picks the right SSH key.\n\n"
        ),
        "guide_pushpull": (
            "2) PUSH / PULL\n"
            "   You don't need anything extra: 'git push' and 'git pull' work just like always, "
            "because the repo's remote already points to the alias '{ssh_host}'.\n\n"
        ),
        "guide_existing": (
            "3) IF YOU ALREADY HAD A REPO CLONED WITH THE NORMAL URL (with '{real_host}')\n"
            "   Update its remote to use this profile:\n"
            "     git remote set-url origin git@{ssh_host}:<the-same-path-it-had-after-the-':'>\n"
            "     git remote -v   (to confirm the change)\n\n"
        ),
        "guide_test": (
            "4) TEST THE SSH CONNECTION\n"
            "   ssh -T git@{ssh_host}\n"
            "   {test_note}"
        ),

        # ssh copier dialog
        "copier_dialog_title": "Setup Completed Successfully",
        "copier_header": "🎉 Profile configured and ready!",
        "copier_key_label": "Copy this public key and add it to your {provider} account:",
        "copier_copy_btn": "Copy SSH Key",
        "copier_copied_title": "Copied",
        "copier_copied_msg": "SSH key copied to clipboard!",
        "copier_guide_label": "Usage guide for this profile:",
        "copier_close_btn": "Close",

        # import/export
        "export_profile_btn": "📤 Export",
        "export_all_btn": "📥 Import All",
        "export_dialog_title": "Export profile: {id}",
        "export_single_title": "Export single profile",
        "export_all_title": "Import all profiles",
        "export_success": "Profile exported successfully",
        "export_all_success": "{n} profile(s) exported",
        "import_select_title": "Select import file",
        "import_success": "{n} profile(s) imported",
        "import_conflict_title": "Profile conflict",
        "import_conflict_msg": "The following profiles already exist: {ids}. Overwrite?",
        "import_invalid_format": "The file is not a valid JSON format",
        "import_version_unsupported": "Unsupported version: {v}",
        "import_overwrite_checkbox": "Overwrite existing profiles",
        "import_confirmed_title": "Confirm import",
        "import_confirmed_msg": "About to import {n} profile(s):\n\n{profiles}\n\nGit and SSH configuration will be created on your machine.",
        "import_error_title": "Import error",
        "import_error_msg": "An error occurred during import:\n{e}",
    },
}


class GitSSHAutomationApp(ctk.CTk):
    KEY_RELEASE_EVENT = "<KeyRelease>"
    FORM_LABEL_COL = 300  # px; wide enough for the longest form label in either language

    GITHUB = "GitHub"
    GITLAB = "GitLab"
    BITBUCKET = "Bitbucket"
    AZURE_DEVOPS = "Azure DevOps"

    SSH_KEY_TYPES = ["rsa", "ed25519", "ecdsa"]
    SSH_KEY_TYPE_BY_PREFIX = {
        "ssh-rsa": "rsa",
        "ssh-ed25519": "ed25519",
        "ecdsa-sha2-nistp256": "ecdsa",
        "ecdsa-sha2-nistp384": "ecdsa",
        "ecdsa-sha2-nistp521": "ecdsa",
    }

    def __init__(self):
        super().__init__()

        # Real size comes later, once the widgets that decide it exist
        # (see _size_window_to_content); this placeholder just avoids a flash
        # of the Tk default 1x1 geometry while everything is being built.
        self.geometry("720x850")
        self._set_window_icon()
        ctk.set_appearance_mode(self._load_theme())

        # Paths
        self.gitconfig_path = os.path.expanduser("~/.gitconfig")
        self.ssh_config_path = os.path.expanduser("~/.ssh/config")
        self.ssh_dir = os.path.expanduser("~/.ssh")
        self.default_projects_base = os.path.expanduser("~/proyectos")

        # Variables
        self.selected_base_path = ctk.StringVar(value="")
        self._last_ssh_host_suggestion = ""

        self.lang = self._load_language()
        self._build_provider_data()
        self._gitleaks_status = None  # None = still checking; see ensure_gitleaks() for the tuple
        self._update = None  # in-app update state; see _start_update_check()/_download_update()
        self._dismissed_notices = set()  # notice keys closed with ✕ this session
        if updater_enabled():
            cleanup_old_installs()  # remove the .exe/.app/.AppImage left by a previous in-app update
        self.create_widgets()
        self._size_window_to_content()
        self._start_gitleaks_check()
        self._start_update_check()

    # ------------------------------------------------------------------
    # Secret scanning (gitleaks)
    # ------------------------------------------------------------------

    def _start_gitleaks_check(self):
        q = queue.Queue()
        threading.Thread(target=lambda: q.put(ensure_gitleaks()), daemon=True).start()

        def poll():
            try:
                self._gitleaks_status = q.get_nowait()
            except queue.Empty:
                self.after(300, poll)
                return
            kind, detail = self._gitleaks_status[:2]
            self.log(self.tr("log_gitleaks_ready", version=detail) if kind == "ok" else self.tr("log_gitleaks_error", e=detail))
            self._render_gitleaks_badge()
            self._render_notice()

        self.after(300, poll)

    def _retry_gitleaks(self):
        self._dismissed_notices.discard("gitleaks_error")
        self._gitleaks_status = None
        self._render_gitleaks_badge()
        self._render_notice()
        self._start_gitleaks_check()

    def _pick_notice(self):
        """Most important pending notice as
        (key, background, text, [(button text, command), ...], progress 0-1 or None), or None.
        progress is not None -> render a progress bar instead of ✕ (something is mid-flight)."""
        status = self._gitleaks_status
        if status and status[0] == "error":
            return ("gitleaks_error", UI.NOTICE_WARN_BG, self.tr("notice_gitleaks_error"),
                    [(self.tr("notice_retry"), self._retry_gitleaks)], None)
        unprotected = [p for p in self.parse_profiles() if not p.get("secret_scan")]
        if unprotected:
            return ("unprotected", UI.NOTICE_WARN_BG, self.tr("secret_scan_notice", count=len(unprotected)),
                    [(self.tr("secret_scan_enable_all"), lambda: self.enable_secret_scan_for(unprotected))], None)
        upd = self._update
        if upd and upd[0] == "available":
            return ("update_available", UI.NOTICE_OK_BG,
                    self.tr("update_notice_available", version=upd[1], current=APP_VERSION),
                    [(self.tr("update_now"), self._download_update),
                     (self.tr("update_later"), self._dismiss_update_notice)], None)
        if upd and upd[0] == "manual":
            return ("update_manual", UI.NOTICE_OK_BG, self.tr("update_notice_manual", version=upd[1]),
                    [(self.tr("update_manual_download"),
                      lambda url=upd[2]["browser_download_url"]: webbrowser.open(url)),
                     (self.tr("update_manual_open"), self._open_releases_page)], None)
        if upd and upd[0] == "downloading":
            return ("update_downloading", UI.NOTICE_OK_BG,
                    self.tr("update_notice_downloading", version=upd[1], pct=upd[2]), [], upd[2] / 100.0)
        if upd and upd[0] == "installing":
            return ("update_installing", UI.NOTICE_OK_BG, self.tr("update_notice_installing", version=upd[1]), [], None)
        if upd and upd[0] == "error":
            return ("update_error", UI.NOTICE_WARN_BG, self.tr("update_notice_error", e=upd[1]),
                    [(self.tr("update_manual_open"), self._open_releases_page)], None)
        if status and status[0] == "ok" and status[2]:
            return ("gitleaks_" + status[2], UI.NOTICE_OK_BG, self.tr("notice_gitleaks_" + status[2], version=status[1]), [], None)
        return None

    def _render_notice(self):
        """Notice bar under the header: visible from every tab, so nothing important lives only in the console."""
        bar = self.notice_bar
        for w in bar.winfo_children():
            w.destroy()
        notice = self._pick_notice()
        if notice and notice[0] in self._dismissed_notices:
            notice = None
        if notice is None:
            bar.pack_forget()
        else:
            key, bg, text, actions, progress = notice
            bar.configure(fg_color=bg)
            bar.pack(after=self.header, fill="x", padx=20, pady=(8, 0))
            color = UI.SUCCESS if bg == UI.NOTICE_OK_BG else UI.WARNING
            if progress is not None:
                # Mid-flight (downloading): no ✕ — closing the app wouldn't stop the swap.
                pb = ctk.CTkProgressBar(bar, width=220, progress_color=color)
                pb.set(progress)
                pb.pack(side="right", padx=12, pady=8)
                ctk.CTkLabel(
                    bar, text=text, text_color=color, justify="left", anchor="w", wraplength=400,
                    font=ctk.CTkFont(size=UI.SIZE_HELP, weight="bold"),
                ).pack(side="left", padx=12, pady=8)
            else:
                ctk.CTkButton(
                    bar, text="✕", width=28, height=28, fg_color="transparent", hover_color=UI.NEUTRAL_BTN,
                    text_color=color, command=lambda: (self._dismissed_notices.add(key), self._render_notice()),
                ).pack(side="right", padx=(0, 6), pady=8)
                for btn_text, command in actions:
                    ctk.CTkButton(bar, text=btn_text, width=max(140, 9 * len(btn_text)), command=command).pack(side="right", padx=6, pady=8)
                ctk.CTkLabel(
                    bar, text=text, text_color=color, justify="left", anchor="w", wraplength=400,
                    font=ctk.CTkFont(size=UI.SIZE_HELP, weight="bold"),
                ).pack(side="left", padx=12, pady=8)
        self._size_window_to_content()  # the bar's buttons/label just changed; re-check the row width

    def _render_gitleaks_badge(self):
        status = self._gitleaks_status
        if status is None:
            text, color = self.tr("gitleaks_badge_checking"), UI.MUTED
        elif status[0] == "ok":
            text, color = self.tr("gitleaks_badge_ok", version=status[1]), UI.SUCCESS
        else:
            text, color = self.tr("gitleaks_badge_error"), UI.WARNING
        self.gitleaks_badge.configure(text=text, text_color=color)
        self._size_window_to_content()  # the badge text just changed; the header row may need more width

    # ------------------------------------------------------------------
    # In-app auto-update (banner under the header; see module docstring above)
    # ------------------------------------------------------------------

    def _open_releases_page(self):
        webbrowser.open(APP_RELEASES_PAGE)

    def _dismiss_update_notice(self):
        # "Después" hides the banner for this session only (no persisted skip, per plan).
        self._dismissed_notices.add("update_available")
        self._render_notice()

    def _start_update_check(self):
        """One API call per start, frozen builds only; any error stays silent (no banner, no log)."""
        if not updater_enabled():
            return
        q = queue.Queue()

        def worker():
            try:
                import urllib.request
                req = urllib.request.Request(APP_REPO_API, headers={"Accept": "application/vnd.github+json", "User-Agent": "GitMultiProfileSSH"})
                with urllib.request.urlopen(req, timeout=10, context=_https_context()) as r:
                    release = json.load(r)
                latest = release["tag_name"].lstrip("v")
                if version_tuple(latest) > version_tuple(APP_VERSION):
                    asset = pick_update_asset(release)
                    if asset:
                        q.put(("available", latest, asset))
                        return
                q.put(("up-to-date", latest))
            except Exception:
                q.put((None, None))

        threading.Thread(target=worker, daemon=True).start()

        def poll():
            try:
                status = q.get_nowait()
            except queue.Empty:
                self.after(300, poll)
                return
            if status[0] == "available":
                _, latest, asset = status
                kind, dest = update_install_info()
                if dest and update_dest_writable(kind, dest):
                    self._update = ("available", latest, asset)
                    self.log(self.tr("log_update_available", version=latest, current=APP_VERSION))
                else:
                    # Not writable (or unknown layout): manual download, deep-linked to the
                    # exact installer so the user never has to hunt through the release page.
                    self._update = ("manual", latest, asset)
                    self.log(self.tr("log_update_manual", version=latest))
            self._render_notice()

        self.after(300, poll)

    def _download_update(self):
        """Banner button: download the release asset, verify its sha256, replace the install, relaunch."""
        _state, version, asset = self._update
        self._update = ("downloading", version, 0)
        self._render_notice()
        q = queue.Queue()

        def worker():
            dmg = None
            new = None
            try:
                kind, dest = update_install_info()
                if not dest:
                    raise RuntimeError("cannot determine where the app is installed")
                if kind == "macos_app":
                    # The DMG itself lands in the (always writable) app data folder; only the
                    # extracted <bundle>.new needs to sit next to the app being replaced.
                    dmg = os.path.join(app_data_dir(), asset["name"])
                    os.makedirs(app_data_dir(), exist_ok=True)
                    download_update(asset, dmg, progress=lambda p: q.put(("progress", p)))
                    q.put(("phase", "installing"))
                    _install_update_macos(dmg, dest)
                else:
                    new = dest + ".new"  # same folder as dest -> same filesystem -> atomic rename
                    download_update(asset, new, progress=lambda p: q.put(("progress", p)))
                    q.put(("phase", "installing"))
                    if kind == "windows_exe":
                        _install_update_windows(dest, new)
                    else:
                        # appimage / linux_binary: one file, replaced atomically while it runs
                        os.chmod(new, 0o755)
                        os.replace(new, dest)
                q.put(("done", version))
            except Exception as e:
                q.put(("error", str(e)))
            finally:
                for leftover in (dmg, new):  # success or error: nothing downloaded lingers
                    if leftover:
                        try:
                            os.remove(leftover)
                        except OSError:
                            pass

        threading.Thread(target=worker, daemon=True).start()
        last_pct = [0]

        def poll():
            try:
                msg = q.get_nowait()
            except queue.Empty:
                self.after(100, poll)
                return
            if msg[0] == "progress":
                if msg[1] != last_pct[0]:  # re-render only when the integer percent moves
                    last_pct[0] = msg[1]
                    self._update = ("downloading", version, msg[1])
                    self._render_notice()
            elif msg[0] == "phase":
                self._update = ("installing", version)
                self._render_notice()
            elif msg[0] == "done":
                self.log(self.tr("log_update_installed", version=version))
                self.after(600, self._relaunch_after_update)
                return
            else:  # error
                self._update = ("error", msg[1])
                self.log(self.tr("log_update_error", e=msg[1]))
                self._render_notice()
                return
            self.after(100, poll)

        self.after(100, poll)

    def _relaunch_after_update(self):
        try:
            relaunch_app()
        except OSError:
            pass  # the new version is installed; if the relaunch fails the user can open it
        self.destroy()

    def _enable_secret_scan(self, gitconfig_path):
        """Points a profile's core.hooksPath at the app-managed hooks folder. Protection is mandatory,
        so there is no 'disable'. git config --file edits only that key, keeping anything else in the file."""
        cmd = ["git", "config", "--file", gitconfig_path, "core.hooksPath",
               self._to_gitconfig_path(gitleaks_paths()["hooks"])]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or f"git config exited {r.returncode}")

    def enable_secret_scan_for(self, profiles):
        for profile in profiles:
            try:
                self._enable_secret_scan(profile["gitconfig_path"])
                self.log(self.tr("log_secret_scan_toggled_on", id=profile["id"]))
            except (OSError, RuntimeError) as e:
                self.log(self.tr("log_secret_scan_error", e=e))
        self.refresh_profile_list()

    def tr(self, key, **kwargs):
        text = I18N.get(self.lang, I18N["es"]).get(key, key)
        return text.format(**kwargs) if kwargs else text

    @staticmethod
    def _load_language():
        try:
            with open(LANG_FILE, "r", encoding="utf-8") as f:
                lang = f.read().strip().lower()
            return lang if lang in I18N else "es"
        except OSError:
            return "es"

    @staticmethod
    def _save_language(lang):
        try:
            with open(LANG_FILE, "w", encoding="utf-8") as f:
                f.write(lang)
        except OSError:
            pass

    THEME_MODES = ("Light", "Dark", "System")

    @classmethod
    def _load_theme(cls):
        try:
            with open(THEME_FILE, "r", encoding="utf-8") as f:
                mode = f.read().strip()
            return mode if mode in cls.THEME_MODES else "System"
        except OSError:
            return "System"

    def _theme_labels(self):
        return dict(zip(self.THEME_MODES, (self.tr("theme_light"), self.tr("theme_dark"), self.tr("theme_system"))))

    def on_theme_changed(self, label):
        mode = {v: k for k, v in self._theme_labels().items()}.get(label, "System")
        ctk.set_appearance_mode(mode)
        try:
            with open(THEME_FILE, "w", encoding="utf-8") as f:
                f.write(mode)
        except OSError:
            pass

    def _build_provider_data(self):
        """(Re)builds every provider-related dict from the current language.
        Instance-level (not class-level) because the 'Other' label and every
        example/note is translated text, and must change when the language does."""
        other = self.tr("other_provider_label")
        default_clone_example = self.tr("default_clone_example")
        default_test_note = self.tr("default_test_note")

        self.OTHER_PROVIDER_LABEL = other
        self.DEFAULT_CLONE_EXAMPLE = default_clone_example
        self.DEFAULT_TEST_NOTE = default_test_note

        # Real SSH host used by each provider (visible in their "Clone with SSH" URL: git@HOST:path/repo.git)
        self.PROVIDER_HOSTS = {
            self.GITHUB: GITHUB_COM,
            self.GITLAB: "gitlab.com",
            self.BITBUCKET: "bitbucket.org",
            self.AZURE_DEVOPS: "ssh.dev.azure.com",
            other: "",
        }

        # Recommended SSH key type for each provider
        self.PROVIDER_KEY_TYPES = {
            self.GITHUB: "ed25519",
            self.GITLAB: "ed25519",
            self.BITBUCKET: "ed25519",
            self.AZURE_DEVOPS: "rsa",
            other: "ed25519",
        }

        # Clone URL shape differs by provider (Azure DevOps uses v3/Org/Project/Repo, not user/repo.git)
        self.PROVIDER_CLONE_EXAMPLES = {
            self.GITHUB: default_clone_example,
            self.GITLAB: default_clone_example,
            self.BITBUCKET: default_clone_example,
            self.AZURE_DEVOPS: self.tr("azure_clone_example"),
            other: default_clone_example,
        }

        # What a successful `ssh -T` auth looks like per provider (some, like Azure/Bitbucket, don't give a friendly shell)
        self.PROVIDER_TEST_NOTES = {
            self.GITHUB: self.tr("provider_note_github"),
            self.GITLAB: self.tr("provider_note_gitlab"),
            self.BITBUCKET: self.tr("provider_note_bitbucket"),
            self.AZURE_DEVOPS: self.tr("provider_note_azure"),
            other: default_test_note,
        }

    def on_language_changed(self, choice):
        new_lang = choice.strip().lower()
        if new_lang == self.lang or new_lang not in I18N:
            return

        # Switching language rebuilds every widget; doing that mid-clone would leave
        # the progress poller writing to destroyed labels.
        if getattr(self, "_clone_busy", False):
            self.lang_switch.set(self.lang.upper())
            return

        state = self._capture_form_state()

        self.lang = new_lang
        self._save_language(new_lang)
        self._build_provider_data()

        for widget in self.winfo_children():
            widget.destroy()
        self.create_widgets()
        self._size_window_to_content()

        self._restore_form_state(state)

    def _capture_form_state(self):
        active_tab = None
        current = self.tabview.get()
        if current == self.TAB_CREATE:
            active_tab = "create"
        elif current == self.TAB_LIST:
            active_tab = "list"
        elif current == self.TAB_CLONE:
            active_tab = "clone"

        provider_value = self.provider_menu.get()
        provider = "OTHER" if provider_value == self.OTHER_PROVIDER_LABEL else provider_value

        return {
            "active_tab": active_tab,
            "profile_id": self.profile_id_entry.get(),
            "git_name": self.git_name_entry.get(),
            "git_email": self.git_email_entry.get(),
            "ssh_host": self.ssh_host_entry.get(),
            "provider": provider,
            "real_host": self.ssh_real_host_entry.get(),
            "gen_ssh": self.gen_ssh_var.get(),
            "advanced": self._advanced_visible,
            "target_dir": self.selected_base_path.get(),
            "clone_profile": self.clone_profile_menu.get() if self._clone_profiles else None,
            "clone_url": self.clone_url_entry.get(),
        }

    def _restore_form_state(self, state):
        self.profile_id_entry.delete(0, "end")
        self.profile_id_entry.insert(0, state["profile_id"])

        self.git_name_entry.delete(0, "end")
        self.git_name_entry.insert(0, state["git_name"])

        self.git_email_entry.delete(0, "end")
        self.git_email_entry.insert(0, state["git_email"])

        provider_value = self.OTHER_PROVIDER_LABEL if state["provider"] == "OTHER" else state["provider"]
        if provider_value in self.PROVIDER_HOSTS:
            self.provider_menu.set(provider_value)

        self.ssh_real_host_entry.delete(0, "end")
        self.ssh_real_host_entry.insert(0, state["real_host"])

        self.ssh_host_entry.delete(0, "end")
        self.ssh_host_entry.insert(0, state["ssh_host"])
        self._last_ssh_host_suggestion = state["ssh_host"]

        self.gen_ssh_var.set(state["gen_ssh"])
        self._set_advanced_visible(state["advanced"])
        self.selected_base_path.set(state["target_dir"])

        self.clone_url_entry.configure(state="normal")
        self.clone_url_entry.delete(0, "end")
        self.clone_url_entry.insert(0, state["clone_url"])
        if state["clone_profile"] and state["clone_profile"] in self._clone_profiles:
            self.clone_profile_menu.set(state["clone_profile"])
        if not self._clone_profiles:
            self.clone_url_entry.configure(state="disabled")
        self.validate_clone_form()

        if state["active_tab"] == "create":
            self.tabview.set(self.TAB_CREATE)
        elif state["active_tab"] == "list":
            self.tabview.set(self.TAB_LIST)
        elif state["active_tab"] == "clone" and self._clone_profiles:
            self.tabview.set(self.TAB_CLONE)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _size_window_to_content(self):
        """Fixed, non-resizable window sized to what the content actually
        needs - not guessed. The old flat "720x850" was shorter than the
        'Crear Perfil' tab actually needs (~1000px), so Tk was silently
        squeezing the console log down to ~18px to make everything else fit -
        that's likely a real reason console feedback felt like it wasn't
        there. Measuring after building fixes that without guessing again.

        Deliberately non-resizable: a resizable window sounded nice, but in
        practice it caused enough friction that it's not worth it here - and
        customtkinter's own reqheight reporting turned out unreliable once a
        window had been resized even once, which made "grow back safely"
        logic fragile. Simplicity wins for this app.
        """
        self.update_idletasks()
        # Width is decided once; later re-measures (notice bar, console, advanced options) only change
        # the height, otherwise the width would jump depending on which tab happens to be open.
        # The single-row contents (header, notice bar) are the exception: their requested width
        # depends on the platform's font metrics (macOS fonts are wider than Linux's) and on the
        # text they show (gitleaks badge, update buttons), and the 720 floor alone clips them
        # mid-glyph — so they re-check the width every time they render.
        content_w = getattr(self, "_window_width", None) or max(720, self.winfo_reqwidth())
        self._window_width = content_w
        row_w = max(720, self.header.winfo_reqwidth() + 40)  # the header packs with padx=20 per side
        if self.notice_bar.winfo_manager():
            row_w = max(row_w, self.notice_bar.winfo_reqwidth() + 40)
        w = max(content_w, row_w)
        h = self.winfo_reqheight()
        self.geometry(f"{w}x{h}")
        self.resizable(False, False)

    def _set_window_icon(self):
        try:
            if sys.platform == "win32":
                # CustomTkinter replaces any iconphoto() with its own icon on Windows; iconbitmap() is the override it respects.
                self.iconbitmap(os.path.join(RESOURCE_DIR, "assets", "icon.ico"))
            else:
                # Keep a reference: Tk drops the image (and the icon) once the PhotoImage is garbage-collected.
                self._icon_image = PhotoImage(file=os.path.join(RESOURCE_DIR, "assets", "icon.png"))
                self.iconphoto(True, self._icon_image)
        except TclError:
            pass  # Missing/unreadable icon is cosmetic; keep the default one.

    def create_widgets(self):
        self.title(f"{self.tr('window_title')} v{APP_VERSION}")
        self.TAB_CREATE = self.tr("tab_create")
        self.TAB_LIST = self.tr("tab_list")
        self.TAB_CLONE = self.tr("tab_clone")

        # Header: title + language switcher
        header = self.header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=20, pady=(15, 0))
        # Packed/unpacked by _render_notice(); created now so refresh_profile_list() can update it.
        self.notice_bar = ctk.CTkFrame(self, corner_radius=8)

        title_lbl = ctk.CTkLabel(header, text=self.tr("header_title"), font=ctk.CTkFont(size=UI.SIZE_HEADER, weight="bold"))
        title_lbl.pack(side="left")
        version_lbl = ctk.CTkLabel(header, text=f"v{APP_VERSION}", text_color=UI.MUTED, font=ctk.CTkFont(size=UI.SIZE_HELP))
        version_lbl.pack(side="left", padx=(8, 0), pady=(6, 0))
        self.gitleaks_badge = ctk.CTkLabel(header, text="", font=ctk.CTkFont(size=UI.SIZE_HELP))
        self.gitleaks_badge.pack(side="left", padx=(10, 0), pady=(6, 0))
        self._render_gitleaks_badge()

        self.lang_switch = ctk.CTkSegmentedButton(header, values=["ES", "EN"], width=100, command=self.on_language_changed)
        self.lang_switch.set(self.lang.upper())
        self.lang_switch.pack(side="right")

        theme_labels = self._theme_labels()
        self.theme_switch = ctk.CTkSegmentedButton(header, values=list(theme_labels.values()), command=self.on_theme_changed)
        self.theme_switch.set(theme_labels[self._load_theme()])
        self.theme_switch.pack(side="right", padx=(0, 10))

        # Tabs: creation form, profile list/management, then cloning (last, needs an existing profile)
        self.tabview = ctk.CTkTabview(self, command=self.on_tab_change)
        self.tabview.pack(fill="both", expand=True, padx=20, pady=5)
        tab_create = self.tabview.add(self.TAB_CREATE)
        tab_list = self.tabview.add(self.TAB_LIST)
        tab_clone = self.tabview.add(self.TAB_CLONE)

        self.create_form_tab(tab_create)
        # Populate the clone tab before the list tab: refresh_profile_list() (called while
        # building the list tab) also refreshes the clone tab's enabled state, so its widgets must exist first.
        self.create_clone_tab(tab_clone)
        self.create_list_tab(tab_list)

        # CONSOLE LOG (collapsible; important events also reach the notice bar, so hiding it loses nothing)
        self.console_toggle_btn = ctk.CTkButton(
            self, text="", height=24, fg_color="transparent", hover_color=UI.NEUTRAL_BTN, text_color=UI.MUTED,
            anchor="w", font=ctk.CTkFont(size=UI.SIZE_HELP), command=lambda: self._set_console_visible(not self._console_visible),
        )
        self.console_toggle_btn.pack(anchor="w", padx=20, pady=(4, 0))
        self.log_box = ctk.CTkTextbox(self, height=140, width=640)
        self.log_box.pack(padx=20, pady=(2, 15))
        self.log_box.insert("0.0", f"{self.tr('console_ready')}\n")
        self.log_box.configure(state="disabled")
        for text in getattr(self, "_pending_log", []):
            self.log(text)
        self._pending_log = []
        self._set_console_visible(getattr(self, "_console_visible", True), force=True)
        self._render_notice()

    def _set_console_visible(self, visible, force=False):
        if not force and visible == self._console_visible:
            return
        self._console_visible = visible
        if visible:
            self._console_unread = 0
            self.log_box.pack(padx=20, pady=(2, 15))
            self.console_toggle_btn.configure(text=self.tr("console_hide"))
        else:
            self.log_box.pack_forget()
            self._update_console_toggle_text()
        self._size_window_to_content()

    def _update_console_toggle_text(self):
        unread = getattr(self, "_console_unread", 0)
        text = self.tr("console_show_unread", count=unread) if unread else self.tr("console_show")
        self.console_toggle_btn.configure(text=text)

    def create_form_tab(self, parent):
        # Main Container
        container = ctk.CTkFrame(parent)
        container.pack(fill="both", expand=True, padx=5, pady=5)

        # SECTION 1: Folder setup
        sect1_lbl = ctk.CTkLabel(container, text=self.tr("section1_title"), font=ctk.CTkFont(size=UI.SIZE_SECTION, weight="bold"))
        sect1_lbl.grid(row=0, column=0, columnspan=3, sticky="w", padx=15, pady=(10, 5))

        sect1_help = ctk.CTkLabel(
            container,
            text=self.tr("section1_help"),
            text_color=UI.MUTED, justify="left", anchor="w", wraplength=480, font=ctk.CTkFont(size=UI.SIZE_HELP)
        )
        sect1_help.grid(row=1, column=0, columnspan=3, sticky="w", padx=15, pady=(0, 10))

        self.path_entry = ctk.CTkEntry(
            container,
            textvariable=self.selected_base_path,
            placeholder_text=self.tr("path_placeholder"),
            width=330,
        )
        self.path_entry.grid(row=2, column=0, columnspan=2, padx=(15, 10), pady=5, sticky="w")

        path_buttons = ctk.CTkFrame(container, fg_color="transparent")
        path_buttons.grid(row=2, column=2, padx=(0, 15), pady=5, sticky="w")

        browse_btn = ctk.CTkButton(path_buttons, text=self.tr("browse_btn"), width=95, command=self.browse_folder)
        browse_btn.pack(side="left", padx=(0, 5))

        new_folder_btn = ctk.CTkButton(path_buttons, text=self.tr("new_folder_btn"), width=95, command=self.create_new_folder)
        new_folder_btn.pack(side="left")

        # SECTION 2: Profile Info
        # Same label-column width here and in the advanced frame, so both blocks line up.
        container.grid_columnconfigure(0, minsize=self.FORM_LABEL_COL)

        sect2_lbl = ctk.CTkLabel(container, text=self.tr("section2_title"), font=ctk.CTkFont(size=UI.SIZE_SECTION, weight="bold"))
        sect2_lbl.grid(row=3, column=0, columnspan=3, sticky="w", padx=15, pady=(15, 5))

        sect2_help = ctk.CTkLabel(
            container,
            text=self.tr("section2_help"),
            text_color=UI.MUTED, justify="left", anchor="w", wraplength=560, font=ctk.CTkFont(size=UI.SIZE_HELP)
        )
        sect2_help.grid(row=4, column=0, columnspan=3, sticky="w", padx=15, pady=(0, 10))

        # Provider first: it drives the real host, the SSH alias and the key type below.
        provider_lbl = ctk.CTkLabel(container, text=self.tr("provider_label"))
        provider_lbl.grid(row=5, column=0, sticky="w", padx=15, pady=5)
        self.provider_menu = ctk.CTkOptionMenu(
            container,
            values=list(self.PROVIDER_HOSTS.keys()),
            width=250,
            command=self.on_provider_selected,
        )
        self.provider_menu.set(self.GITHUB)
        self.provider_menu.grid(row=5, column=1, columnspan=2, sticky="w", padx=15, pady=5)

        # Profile ID
        p_id_lbl = ctk.CTkLabel(container, text=self.tr("profile_id_label"))
        p_id_lbl.grid(row=6, column=0, sticky="w", padx=15, pady=5)
        self.profile_id_entry = ctk.CTkEntry(container, placeholder_text=self.tr("profile_id_placeholder"), width=250)
        self.profile_id_entry.grid(row=6, column=1, columnspan=2, sticky="w", padx=15, pady=5)
        self.profile_id_entry.bind(self.KEY_RELEASE_EVENT, self.update_ssh_host_suggestion)

        p_id_help_lbl = ctk.CTkLabel(
            container,
            text=self.tr("profile_id_help"),
            text_color=UI.MUTED, justify="left", anchor="w", wraplength=560, font=ctk.CTkFont(size=UI.SIZE_HELP),
        )
        p_id_help_lbl.grid(row=7, column=0, columnspan=3, sticky="w", padx=15, pady=(0, 5))

        # Git Name
        p_name_lbl = ctk.CTkLabel(container, text=self.tr("git_name_label"))
        p_name_lbl.grid(row=8, column=0, sticky="w", padx=15, pady=5)
        self.git_name_entry = ctk.CTkEntry(container, placeholder_text=self.tr("git_name_placeholder"), width=250)
        self.git_name_entry.grid(row=8, column=1, columnspan=2, sticky="w", padx=15, pady=5)

        # Git Email
        p_email_lbl = ctk.CTkLabel(container, text=self.tr("git_email_label"))
        p_email_lbl.grid(row=9, column=0, sticky="w", padx=15, pady=5)
        self.git_email_entry = ctk.CTkEntry(container, placeholder_text=self.tr("git_email_placeholder"), width=250)
        self.git_email_entry.grid(row=9, column=1, columnspan=2, sticky="w", padx=15, pady=5)

        # Always on for new profiles (not optional), shown so the user knows it's there.
        secret_scan_lbl = ctk.CTkLabel(
            container, text=self.tr("secret_scan_included"), text_color=UI.SUCCESS,
            justify="left", anchor="w", wraplength=560, font=ctk.CTkFont(size=UI.SIZE_HELP, weight="bold"),
        )
        secret_scan_lbl.grid(row=10, column=0, columnspan=3, sticky="w", padx=15, pady=(10, 0))

        # ADVANCED (collapsed by default): the defaults derived from the provider are right for most people.
        self.advanced_btn = ctk.CTkButton(
            container, text=self.tr("advanced_show"), fg_color="transparent", hover_color=UI.NEUTRAL_BTN,
            text_color=("gray20", "gray80"), anchor="w", command=lambda: self._set_advanced_visible(not self._advanced_visible),
        )
        self.advanced_btn.grid(row=11, column=0, columnspan=3, sticky="w", padx=10, pady=(10, 0))

        self.advanced_frame = ctk.CTkFrame(container, fg_color="transparent")
        self.advanced_frame.grid(row=12, column=0, columnspan=3, sticky="we")
        self.advanced_frame.grid_columnconfigure(0, minsize=self.FORM_LABEL_COL)
        adv = self.advanced_frame

        # Host SSH (custom mapping)
        ssh_host_lbl = ctk.CTkLabel(adv, text=self.tr("ssh_host_label"))
        ssh_host_lbl.grid(row=0, column=0, sticky="w", padx=15, pady=5)
        self.ssh_host_entry = ctk.CTkEntry(adv, placeholder_text=self.tr("ssh_host_placeholder"), width=250)
        self.ssh_host_entry.grid(row=0, column=1, sticky="w", padx=15, pady=5)

        # True Host
        ssh_real_host_lbl = ctk.CTkLabel(adv, text=self.tr("real_host_label"))
        ssh_real_host_lbl.grid(row=1, column=0, sticky="w", padx=15, pady=5)
        self.ssh_real_host_entry = ctk.CTkEntry(adv, placeholder_text=self.tr("real_host_placeholder"), width=250)
        self.ssh_real_host_entry.grid(row=1, column=1, sticky="w", padx=15, pady=5)
        self.ssh_real_host_entry.insert(0, self.PROVIDER_HOSTS[self.GITHUB])
        self.ssh_real_host_entry.bind(self.KEY_RELEASE_EVENT, self.update_ssh_host_suggestion)

        # Auto-gen SSH Checkbox
        self.gen_ssh_var = ctk.BooleanVar(value=True)
        self.gen_ssh_chk = ctk.CTkCheckBox(adv, text=self.tr("gen_ssh_checkbox"), variable=self.gen_ssh_var, command=self.update_key_type_visibility)
        self.gen_ssh_chk.grid(row=2, column=0, columnspan=2, sticky="w", padx=15, pady=(10, 5))

        # SSH Key Type (disabled when gen_ssh is unchecked)
        ssh_key_type_lbl = ctk.CTkLabel(adv, text=self.tr("edit_key_type_label"))
        ssh_key_type_lbl.grid(row=3, column=0, sticky="w", padx=15, pady=(5, 0))
        self.ssh_key_type_var = ctk.StringVar(value="ed25519")
        self.ssh_key_type_menu = ctk.CTkOptionMenu(
            adv,
            values=self.SSH_KEY_TYPES,
            variable=self.ssh_key_type_var,
            width=250,
        )
        self.ssh_key_type_menu.grid(row=3, column=1, sticky="w", padx=15, pady=(5, 0))

        key_type_help = ctk.CTkLabel(
            adv,
            text=self.tr("key_type_help"),
            text_color=UI.MUTED, justify="left", anchor="w", wraplength=560, font=ctk.CTkFont(size=UI.SIZE_HELP),
        )
        key_type_help.grid(row=4, column=0, columnspan=2, sticky="w", padx=15, pady=(2, 5))

        self._advanced_visible = True
        self._set_advanced_visible(False, resize=False)

        # ACTION BUTTON
        self.run_btn = ctk.CTkButton(container, text=self.tr("run_btn"), font=ctk.CTkFont(size=UI.SIZE_LG, weight="bold"), height=40, width=280, command=self.execute_automation)
        self.run_btn.grid(row=13, column=0, columnspan=3, pady=(15, 10))

        # Enter submits the form from any text field.
        for entry in (self.path_entry, self.profile_id_entry, self.git_name_entry, self.git_email_entry,
                      self.ssh_host_entry, self.ssh_real_host_entry):
            entry.bind("<Return>", lambda _e: self.execute_automation())

        self.update_ssh_host_suggestion()

    def _set_advanced_visible(self, visible, resize=True):
        if visible == self._advanced_visible:
            return
        self._advanced_visible = visible
        if visible:
            self.advanced_frame.grid()
        else:
            self.advanced_frame.grid_remove()
        self.advanced_btn.configure(text=self.tr("advanced_hide" if visible else "advanced_show"))
        if resize:
            self._size_window_to_content()

    def update_key_type_visibility(self):
        """Show/hide SSH key type selector based on 'gen_ssh' checkbox."""
        if self.gen_ssh_var.get():
            self.ssh_key_type_menu.configure(state="normal")
        else:
            self.ssh_key_type_menu.configure(state="disabled")

    def on_provider_selected(self, choice):
        host = self.PROVIDER_HOSTS.get(choice, "")
        self.ssh_real_host_entry.delete(0, "end")
        if host:
            self.ssh_real_host_entry.insert(0, host)
            self.ssh_real_host_entry.configure(state="normal")
        else:
            self.ssh_real_host_entry.configure(placeholder_text=self.tr("self_hosted_placeholder"))
            self._set_advanced_visible(True)

        # Auto-select recommended SSH key type for this provider
        recommended_key_type = self.PROVIDER_KEY_TYPES.get(choice, "ed25519")
        self.ssh_key_type_var.set(recommended_key_type)

        self.update_ssh_host_suggestion()

    def update_ssh_host_suggestion(self, _event=None):
        """Keep the SSH alias in sync with 'provider-profile' unless the user typed a custom one."""
        real_host = self.ssh_real_host_entry.get().strip()
        profile_id = self.profile_id_entry.get().strip().lower()
        if not real_host:
            return

        suggestion = f"{real_host}-{profile_id}" if profile_id else real_host
        current = self.ssh_host_entry.get().strip()

        if current == "" or current == self._last_ssh_host_suggestion:
            self.ssh_host_entry.delete(0, "end")
            self.ssh_host_entry.insert(0, suggestion)
            self._last_ssh_host_suggestion = suggestion

    def create_clone_tab(self, parent):
        self._clone_profiles = {}

        # Clone runs in a worker thread; these hold its state while it does.
        self._clone_busy = False
        self._clone_proc = None
        self._clone_queue = None
        self._clone_cancel_requested = False
        self._clone_dest = ""
        self._clone_indeterminate = False

        container = ctk.CTkFrame(parent)
        container.pack(fill="both", expand=True, padx=5, pady=5)

        title_lbl = ctk.CTkLabel(container, text=self.tr("clone_title"), font=ctk.CTkFont(size=UI.SIZE_SECTION, weight="bold"))
        title_lbl.grid(row=0, column=0, columnspan=2, sticky="w", padx=15, pady=(10, 15))

        profile_lbl = ctk.CTkLabel(container, text=self.tr("clone_profile_label"))
        profile_lbl.grid(row=1, column=0, sticky="w", padx=15, pady=5)

        profile_row = ctk.CTkFrame(container, fg_color="transparent")
        profile_row.grid(row=1, column=1, sticky="w", padx=15, pady=5)
        self.clone_profile_menu = ctk.CTkOptionMenu(
            profile_row, values=[self.tr("clone_no_profiles_option")], width=250, command=self.on_clone_profile_selected,
        )
        self.clone_profile_menu.pack(side="left", padx=(0, 5))
        self.clone_refresh_btn = ctk.CTkButton(profile_row, text="🔄", width=32, command=self.refresh_clone_profiles)
        self.clone_refresh_btn.pack(side="left")

        url_lbl = ctk.CTkLabel(container, text=self.tr("clone_url_label"))
        url_lbl.grid(row=2, column=0, columnspan=2, sticky="w", padx=15, pady=(15, 0))

        self.clone_url_entry = ctk.CTkEntry(container, placeholder_text=self.tr("clone_url_placeholder"), width=480)
        self.clone_url_entry.grid(row=3, column=0, columnspan=2, sticky="w", padx=15, pady=5)
        self.clone_url_entry.bind(self.KEY_RELEASE_EVENT, lambda _e: self.validate_clone_form())

        self.clone_status_lbl = ctk.CTkLabel(container, text=self.tr("clone_status_initial"), justify="left", anchor="w", wraplength=480)
        self.clone_status_lbl.grid(row=4, column=0, columnspan=2, sticky="w", padx=15, pady=(10, 15))

        # Live progress (hidden until a clone starts)
        self.clone_progress_frame = ctk.CTkFrame(container, fg_color="transparent")
        self.clone_progress_frame.grid(row=5, column=0, columnspan=2, sticky="we", padx=15, pady=(0, 5))
        self.clone_progress_frame.grid_remove()

        self.clone_progress_bar = ctk.CTkProgressBar(self.clone_progress_frame, width=480)
        self.clone_progress_bar.set(0)
        self.clone_progress_bar.pack(fill="x", pady=(0, 5))

        self.clone_phase_lbl = ctk.CTkLabel(
            self.clone_progress_frame, text="", justify="left", anchor="w",
            wraplength=480, font=ctk.CTkFont(size=UI.SIZE_BODY),
        )
        self.clone_phase_lbl.pack(fill="x")

        self.clone_btn = ctk.CTkButton(container, text=self.tr("clone_btn"), state="disabled", command=self.do_clone_repo)
        self.clone_btn.grid(row=6, column=0, columnspan=2, pady=10)

        self._build_clone_result_card(container)

        self.refresh_clone_profiles()

    def _build_clone_result_card(self, container):
        """Persistent result panel: what used to be a messagebox that vanished on OK.
        Success keeps the path on screen with follow-up actions; failure keeps a
        friendly explanation plus the raw stderr behind a toggle."""
        self.clone_result_card = ctk.CTkFrame(container, border_width=1, fg_color="transparent")
        self.clone_result_card.grid(row=7, column=0, columnspan=2, sticky="we", padx=15, pady=(0, 15))
        self.clone_result_card.grid_remove()

        self.clone_result_title = ctk.CTkLabel(
            self.clone_result_card, text="", anchor="w", font=ctk.CTkFont(size=UI.SIZE_SECTION, weight="bold"),
        )
        self.clone_result_title.pack(fill="x", padx=12, pady=(10, 2))

        self.clone_result_msg = ctk.CTkLabel(
            self.clone_result_card, text="", justify="left", anchor="w", wraplength=460,
        )
        self.clone_result_msg.pack(fill="x", padx=12, pady=(0, 8))

        # Success actions
        self.clone_ok_actions = ctk.CTkFrame(self.clone_result_card, fg_color="transparent")
        self.clone_open_btn = ctk.CTkButton(
            self.clone_ok_actions, text=self.tr("clone_open_folder_btn"), width=140,
            command=lambda: self._open_in_file_manager(self._clone_dest),
        )
        self.clone_open_btn.pack(side="left", padx=(0, 5))
        self.clone_copy_path_btn = ctk.CTkButton(
            self.clone_ok_actions, text=self.tr("clone_copy_path_btn"), width=130, command=self._copy_clone_path,
        )
        self.clone_copy_path_btn.pack(side="left", padx=(0, 5))
        self.clone_another_btn = ctk.CTkButton(
            self.clone_ok_actions, text=self.tr("clone_another_btn"), width=130,
            fg_color=UI.NEUTRAL_BTN, command=self._reset_clone_form,
        )
        self.clone_another_btn.pack(side="left")

        # Error details (collapsed by default)
        self.clone_details_btn = ctk.CTkButton(
            self.clone_result_card, text=self.tr("clone_details_show_btn"), width=180,
            fg_color="transparent", border_width=1, command=self._toggle_clone_details,
        )
        self.clone_details_box = ctk.CTkTextbox(self.clone_result_card, height=110, wrap="word")
        self._clone_details_open = False
        self._clone_details_text = ""

    def _hide_clone_result(self):
        self.clone_result_card.grid_remove()
        self.clone_ok_actions.pack_forget()
        self.clone_details_btn.pack_forget()
        self.clone_details_box.pack_forget()
        self._clone_details_open = False

    def _show_clone_result(self, kind, title, message, details=""):
        """kind: 'ok' | 'error' | 'cancel'"""
        colors = {"ok": UI.SUCCESS, "error": UI.ERROR, "cancel": UI.WARNING}
        color = colors[kind]

        self._hide_clone_result()
        self.clone_result_card.configure(border_color=color)
        self.clone_result_title.configure(text=title, text_color=color)
        self.clone_result_msg.configure(text=message)

        if kind == "ok":
            self.clone_ok_actions.pack(fill="x", padx=12, pady=(0, 12))
        elif details:
            self._clone_details_text = details
            self.clone_details_btn.configure(text=self.tr("clone_details_show_btn"))
            self.clone_details_btn.pack(anchor="w", padx=12, pady=(0, 12))

        self.clone_result_card.grid()

    def _toggle_clone_details(self):
        if self._clone_details_open:
            self.clone_details_box.pack_forget()
            self.clone_details_btn.configure(text=self.tr("clone_details_show_btn"))
            self._clone_details_open = False
            return

        self.clone_details_box.configure(state="normal")
        self.clone_details_box.delete("0.0", "end")
        self.clone_details_box.insert("0.0", self._clone_details_text)
        self.clone_details_box.configure(state="disabled")
        self.clone_details_box.pack(fill="x", padx=12, pady=(0, 12))
        self.clone_details_btn.configure(text=self.tr("clone_details_hide_btn"))
        self._clone_details_open = True

    def _copy_clone_path(self):
        self.clipboard_clear()
        self.clipboard_append(self._clone_dest)
        self.log(self.tr("clone_path_copied"))

    def _reset_clone_form(self):
        self.clone_url_entry.delete(0, "end")
        self._hide_clone_result()
        self.validate_clone_form()
        self.clone_url_entry.focus_set()

    def _open_in_file_manager(self, path):
        if not path or not os.path.isdir(path):
            return
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", path])
            elif os.name == "nt":
                os.startfile(path)  # noqa: S606  (Windows-only API, no shell involved)
            else:
                subprocess.Popen(["xdg-open", path])
        except OSError as e:
            self.log(self.tr("log_open_folder_error", e=str(e)))

    def refresh_clone_profiles(self):
        # A clone in flight owns the tab's widget states; don't fight it.
        if self._clone_busy:
            return

        profiles = self.parse_profiles()
        self._clone_profiles = {p["id"]: p for p in profiles}

        has_profiles = bool(self._clone_profiles)
        values = list(self._clone_profiles.keys()) or [self.tr("clone_no_profiles_create_first")]
        self.clone_profile_menu.configure(values=values, state="normal" if has_profiles else "disabled")
        if self.clone_profile_menu.get() not in values:
            self.clone_profile_menu.set(values[0])

        self.clone_url_entry.configure(state="normal" if has_profiles else "disabled")
        self._set_clone_tab_enabled(has_profiles)

        self.validate_clone_form()

    def _set_clone_tab_enabled(self, enabled):
        """Locks the 'Clone Repo' tab itself (not just the button inside it) until a profile exists."""
        try:
            tab_button = self.tabview._segmented_button._buttons_dict.get(self.TAB_CLONE)
        except AttributeError:
            tab_button = None
        if tab_button is None:
            return

        tab_button.configure(state="normal" if enabled else "disabled")

        # If the tab just got disabled while the user was on it, bounce back to a usable tab.
        if not enabled and self.tabview.get() == self.TAB_CLONE:
            self.tabview.set(self.TAB_CREATE)

    def on_clone_profile_selected(self, _choice=None):
        self.validate_clone_form()

    @staticmethod
    def parse_ssh_clone_url(url):
        """Accepts both scp-like (git@host:path) and ssh:// (ssh://git@host[:port]/path) SSH clone URLs."""
        url = url.strip()

        m = re.match(r"^ssh://(?P<user>[^@/]+)@(?P<host>[^:/]+)(?P<port>:\d+)?/(?P<path>.+)$", url)
        if m:
            return {"user": m.group("user"), "host": m.group("host"), "port": m.group("port") or "", "path": m.group("path"), "style": "ssh"}

        m = re.match(r"^(?P<user>[^@\s]+)@(?P<host>[^:\s]+):(?P<path>.+)$", url)
        if m:
            return {"user": m.group("user"), "host": m.group("host"), "port": "", "path": m.group("path"), "style": "scp"}

        return None

    @staticmethod
    def build_aliased_clone_url(parsed, alias_host):
        if parsed["style"] == "ssh":
            return f"ssh://{parsed['user']}@{alias_host}{parsed['port']}/{parsed['path']}"
        return f"{parsed['user']}@{alias_host}:{parsed['path']}"

    @staticmethod
    def repo_name_from_path(path):
        """Folder name git will create: last path segment without the '.git' suffix."""
        segments = [s for s in path.strip("/").split("/") if s]
        if not segments:
            return ""
        name = segments[-1]
        return name[:-4] if name.lower().endswith(".git") else name

    @staticmethod
    def extract_repo_organization(path):
        """Get the organization/owner segment from a repo path.
        Azure DevOps paths look like 'v3/Organization/Project/Repo'; every other
        provider (GitHub/GitLab/Bitbucket/self-hosted) puts the owner/org first."""
        segments = [s for s in path.strip("/").split("/") if s]
        if not segments:
            return ""
        if segments[0].lower() == "v3" and len(segments) >= 2:
            return segments[1]
        return segments[0]

    def _set_clone_status(self, text, ok, neutral=False):
        # Tuple colors so the status stays readable in both light and dark mode.
        # neutral: a hint for a form not filled in yet, not an error the user made.
        color = UI.MUTED if neutral else UI.SUCCESS if ok else UI.ERROR
        self.clone_status_lbl.configure(text=text, text_color=color)
        self.clone_btn.configure(state="normal" if ok else "disabled")

    def find_matching_profile_for_url(self, url):
        """Try to find a profile that matches the given clone URL's host and organization."""
        parsed = self.parse_ssh_clone_url(url)
        if not parsed:
            return None

        url_host = parsed["host"].lower()
        url_org = self.extract_repo_organization(parsed["path"]).lower()

        for profile_id, profile in self._clone_profiles.items():
            if profile["real_host"].lower() == url_host and profile_id.lower() == url_org:
                return profile_id

        return None

    def validate_clone_form(self):
        if self._clone_busy:
            return

        url = self.clone_url_entry.get().strip()

        # Try to auto-select matching profile if URL is valid
        if url:
            parsed = self.parse_ssh_clone_url(url)
            if parsed:
                matching_profile_id = self.find_matching_profile_for_url(url)
                if matching_profile_id and matching_profile_id in self._clone_profiles:
                    current = self.clone_profile_menu.get()
                    if current != matching_profile_id:
                        self.clone_profile_menu.set(matching_profile_id)

        profile_id = self.clone_profile_menu.get()
        profile = self._clone_profiles.get(profile_id)

        if not profile:
            self._set_clone_status(self.tr("clone_status_no_profiles"), ok=False)
            return

        if not profile.get("ssh_key_path"):
            self._set_clone_status(self.tr("clone_status_no_ssh", id=profile_id), ok=False)
            return

        if not url:
            self._set_clone_status(self.tr("clone_status_no_url"), ok=False, neutral=True)
            return

        parsed = self.parse_ssh_clone_url(url)
        if not parsed:
            self._set_clone_status(self.tr("clone_status_invalid_url"), ok=False)
            return

        if parsed["host"].lower() != profile["real_host"].lower():
            self._set_clone_status(
                self.tr("clone_status_host_mismatch", host=parsed["host"], id=profile_id, real_host=profile["real_host"]),
                ok=False,
            )
            return

        org = self.extract_repo_organization(parsed["path"])
        if org.lower() != profile_id.lower():
            self._set_clone_status(self.tr("clone_status_org_mismatch", org=org, id=profile_id), ok=False)
            return

        repo_name = self.repo_name_from_path(parsed["path"])
        self._set_clone_status(
            self.tr(
                "clone_status_ok",
                alias=profile["ssh_host"],
                dest=os.path.join(profile["target_dir"], repo_name),
            ),
            ok=True,
        )

    # ------------------------------------------------------------------
    # Clone execution (worker thread + queue polled from the UI thread)
    # ------------------------------------------------------------------

    # Git writes progress to stderr, updating in place with '\r'. LC_ALL=C keeps
    # these phase names in English so they stay parseable on localized systems.
    CLONE_PROGRESS_RE = re.compile(
        r"^(Counting objects|Compressing objects|Receiving objects|Resolving deltas|Updating files):\s+(\d+)%(.*)$"
    )
    CLONE_PHASE_KEYS = {
        "Counting objects": "clone_phase_counting",
        "Compressing objects": "clone_phase_compressing",
        "Receiving objects": "clone_phase_receiving",
        "Resolving deltas": "clone_phase_resolving",
        "Updating files": "clone_phase_checkout",
    }
    # Ordered: the first match wins, so specific causes beat generic ones.
    CLONE_ERROR_HINTS = (
        (("permission denied (publickey)", "permission denied", "authentication failed"), "clone_err_publickey"),
        (("host key verification failed", "remote host identification has changed"), "clone_err_host_key"),
        (("could not resolve hostname", "connection timed out", "connection refused",
          "network is unreachable", "operation timed out"), "clone_err_network"),
        (("already exists and is not an empty directory",), "clone_err_dest_exists_git"),
        (("repository not found", "does not exist", "no such repository",
          "does not appear to be a git repository", "not found",
          "access denied", "you do not have permission"), "clone_err_repo_not_found"),
    )

    def _clone_preflight(self, profile, dest_dir):
        """Cheap local checks so the common failures are explained before git runs.
        Returns a ready-to-show error message, or None when everything looks fine."""
        if shutil.which("git") is None:
            return self.tr("clone_err_no_git")

        key_path = profile.get("ssh_key_path") or ""
        if key_path and not os.path.isfile(os.path.expanduser(key_path)):
            return self.tr("clone_err_key_missing", path=key_path)

        target_dir = profile["target_dir"]
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError:
            return self.tr("clone_err_dir_not_writable", dir=target_dir)
        if not os.access(target_dir, os.W_OK):
            return self.tr("clone_err_dir_not_writable", dir=target_dir)

        if os.path.exists(dest_dir):
            return self.tr("clone_err_dest_exists", dest=dest_dir)

        return None

    def do_clone_repo(self):
        if self._clone_busy:
            return

        profile_id = self.clone_profile_menu.get()
        profile = self._clone_profiles.get(profile_id)
        url = self.clone_url_entry.get().strip()
        parsed = self.parse_ssh_clone_url(url) if url else None

        if not profile or not parsed:
            self.validate_clone_form()
            return

        host_ok = parsed["host"].lower() == profile["real_host"].lower()
        org_ok = self.extract_repo_organization(parsed["path"]).lower() == profile_id.lower()
        if not host_ok or not org_ok:
            self.validate_clone_form()
            return

        repo_name = self.repo_name_from_path(parsed["path"])
        dest_dir = os.path.join(profile["target_dir"], repo_name)

        problem = self._clone_preflight(profile, dest_dir)
        if problem:
            self.log(self.tr("log_clone_error", e=problem))
            self._show_clone_result("error", self.tr("clone_result_err_title"), problem)
            return

        aliased_url = self.build_aliased_clone_url(parsed, profile["ssh_host"])

        self._hide_clone_result()
        self.log(self.tr("log_clone_start", dir=profile["target_dir"], id=profile_id))
        self.log(self.tr("log_clone_cmd", url=aliased_url))

        self._clone_dest = dest_dir
        self._clone_queue = queue.Queue()
        self._clone_cancel_requested = False
        self._set_clone_busy(True, repo_name=repo_name, host=parsed["host"])

        self._clone_thread = threading.Thread(
            target=self._clone_worker,
            args=(aliased_url, profile["target_dir"], self._clone_queue),
            daemon=True,
        )
        self._clone_thread.start()
        self.after(100, self._poll_clone_queue)

    def _set_clone_busy(self, busy, repo_name="", host=""):
        self._clone_busy = busy

        entry_state = "disabled" if busy else "normal"
        self.clone_url_entry.configure(state=entry_state)
        self.clone_profile_menu.configure(state=entry_state)
        self.clone_refresh_btn.configure(state=entry_state)

        if busy:
            self.clone_btn.configure(text=self.tr("clone_btn_cancel"), state="normal", command=self.cancel_clone)
            self._set_clone_status_busy(repo_name)
            self.clone_progress_frame.grid()
            self.clone_phase_lbl.configure(text=self.tr("clone_phase_starting", host=host))
            self._start_clone_indeterminate()
        else:
            self.clone_btn.configure(text=self.tr("clone_btn"), command=self.do_clone_repo)
            self._stop_clone_indeterminate()
            self.clone_progress_frame.grid_remove()
            self.validate_clone_form()

    def _set_clone_status_busy(self, repo_name):
        self.clone_status_lbl.configure(
            text=self.tr("clone_status_busy", repo=repo_name),
            text_color=("gray20", "gray80"),
        )

    def _start_clone_indeterminate(self):
        # No percentage exists until git starts transferring, so pulse instead of lying with 0%.
        self.clone_progress_bar.configure(mode="indeterminate")
        self.clone_progress_bar.start()
        self._clone_indeterminate = True

    def _stop_clone_indeterminate(self):
        if self._clone_indeterminate:
            self.clone_progress_bar.stop()
            self.clone_progress_bar.configure(mode="determinate")
            self._clone_indeterminate = False
        self.clone_progress_bar.set(0)

    @staticmethod
    def _iter_git_progress(stream):
        """Yield git's stderr in '\\r'/'\\n'-delimited chunks. Reading by line would
        buffer the whole progress meter into one blob that only arrives at the end."""
        buf = []
        while True:
            ch = stream.read(1)
            if not ch:
                break
            if ch in ("\r", "\n"):
                chunk = "".join(buf).strip()
                buf = []
                if chunk:
                    yield chunk
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            yield tail

    def _clone_worker(self, aliased_url, cwd, q):
        """Runs off the UI thread: only touches the queue, never a widget."""
        try:
            clone_env = os.environ.copy()
            # accept-new: acepta llaves de hosts nuevos sin prompt interactivo
            # (la app no tiene terminal), pero sigue rechazando llaves cambiadas.
            clone_env["GIT_SSH_COMMAND"] = "ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes"
            clone_env["GIT_TERMINAL_PROMPT"] = "0"
            clone_env["LC_ALL"] = "C"

            proc = subprocess.Popen(
                ["git", "clone", "--progress", aliased_url],
                cwd=cwd,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, env=clone_env,
            )
            self._clone_proc = proc
            # Cancel may have landed in the gap between Popen and this assignment.
            if self._clone_cancel_requested:
                proc.terminate()

            captured = []
            for chunk in self._iter_git_progress(proc.stderr):
                captured.append(chunk)
                q.put(("progress", chunk))
            proc.wait()

            if self._clone_cancel_requested:
                q.put(("cancelled", None))
            elif proc.returncode != 0:
                q.put(("error", "\n".join(captured).strip() or self.tr("git_clone_failed")))
            else:
                q.put(("done", None))
        except Exception as e:  # noqa: BLE001 - anything here must reach the UI, not die silently
            q.put(("error", str(e)))
        finally:
            self._clone_proc = None

    def _poll_clone_queue(self):
        q = self._clone_queue
        if q is None:
            return

        try:
            while True:
                kind, payload = q.get_nowait()
                if kind == "progress":
                    self._on_clone_progress(payload)
                elif kind == "done":
                    self._on_clone_done()
                    return
                elif kind == "cancelled":
                    self._on_clone_cancelled()
                    return
                elif kind == "error":
                    self._on_clone_error(payload)
                    return
        except queue.Empty:
            pass

        self.after(100, self._poll_clone_queue)

    def _on_clone_progress(self, chunk):
        m = self.CLONE_PROGRESS_RE.match(chunk)
        if not m:
            # Non-progress chatter ("Cloning into...", "remote: ...") belongs in the console.
            self.log(chunk)
            return

        phase, pct_text, rest = m.group(1), m.group(2), m.group(3)
        pct = int(pct_text)

        if self._clone_indeterminate:
            self._stop_clone_indeterminate()
        self.clone_progress_bar.set(pct / 100)

        # "Receiving objects: 16% (62/383), 3.29 MiB | 831.00 KiB/s" -> keep the rate.
        extra = ""
        if phase == "Receiving objects" and "," in rest:
            rate = rest.split(",", 1)[1].strip().removesuffix(", done.").strip()
            extra = f" · {rate}" if rate else ""

        self.clone_phase_lbl.configure(
            text=self.tr(self.CLONE_PHASE_KEYS[phase], pct=pct, extra=extra)
        )

    def _on_clone_done(self):
        self._clone_queue = None
        self._set_clone_busy(False)
        self.log(self.tr("log_clone_ok", dir=self._clone_dest))
        self._show_clone_result("ok", self.tr("clone_result_ok_title"), self._clone_dest)
        self.clone_url_entry.delete(0, "end")
        self.validate_clone_form()

    def _on_clone_cancelled(self):
        self._clone_queue = None
        self._set_clone_busy(False)
        self.log(self.tr("log_clone_cancelled"))

        # Pre-flight guaranteed this folder didn't exist, so a partial one is ours to remove.
        if self._clone_dest and os.path.isdir(self._clone_dest):
            shutil.rmtree(self._clone_dest, ignore_errors=True)
            self.log(self.tr("log_clone_partial_removed", dest=self._clone_dest))

        self._show_clone_result(
            "cancel", self.tr("clone_result_cancel_title"), self.tr("clone_result_cancel_msg"),
        )

    def _on_clone_error(self, stderr_text):
        self._clone_queue = None
        self._set_clone_busy(False)
        self.log(self.tr("log_clone_error", e=stderr_text.replace("\n", " | ")))

        # git may have left a half-written folder behind; it would block the retry.
        if self._clone_dest and os.path.isdir(self._clone_dest):
            shutil.rmtree(self._clone_dest, ignore_errors=True)

        self._show_clone_result(
            "error", self.tr("clone_result_err_title"),
            self._friendly_clone_error(stderr_text), details=stderr_text,
        )

    def _friendly_clone_error(self, stderr_text):
        lowered = stderr_text.lower()
        for needles, key in self.CLONE_ERROR_HINTS:
            if any(n in lowered for n in needles):
                return self.tr(key)
        return self.tr("clone_err_unknown")

    def cancel_clone(self):
        if not self._clone_busy:
            return

        self._clone_cancel_requested = True
        self.clone_phase_lbl.configure(text=self.tr("clone_phase_cancelling"))
        self.clone_btn.configure(state="disabled")

        proc = self._clone_proc
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass

    def create_list_tab(self, parent):
        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.pack(fill="x", padx=5, pady=(5, 0))

        list_lbl = ctk.CTkLabel(header, text=self.tr("list_title"), font=ctk.CTkFont(size=UI.SIZE_SECTION, weight="bold"))
        list_lbl.pack(side="left", padx=10, pady=10)

        refresh_btn = ctk.CTkButton(header, text=self.tr("refresh_btn"), width=100, command=self.refresh_profile_list)
        refresh_btn.pack(side="right", padx=10, pady=10)

        clean_orphans_btn = ctk.CTkButton(header, text=self.tr("orphan_clean_btn"), width=150, command=self.open_orphan_cleanup_dialog)
        clean_orphans_btn.pack(side="right", padx=(10, 0), pady=10)

        self.profiles_scroll = ctk.CTkScrollableFrame(parent, width=600, height=400)
        self.profiles_scroll.pack(fill="both", expand=True, padx=5, pady=(0, 5))

        self.refresh_profile_list()

    def on_tab_change(self):
        current_tab = self.tabview.get()
        if current_tab == self.TAB_LIST:
            self.refresh_profile_list()
        elif current_tab == self.TAB_CLONE:
            self.refresh_clone_profiles()

    def log(self, text):
        # The first profile refresh runs while the tabs are still being built,
        # before the console exists; keep those lines and flush them once it does.
        if not hasattr(self, "log_box"):
            self._pending_log = getattr(self, "_pending_log", []) + [text]
            return
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f">> {text}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")
        if not getattr(self, "_console_visible", True):
            self._console_unread = getattr(self, "_console_unread", 0) + 1
            self._update_console_toggle_text()

    def browse_folder(self):
        # Selects an EXISTING folder as-is (no subfolder appended later).
        current = self.selected_base_path.get().strip()
        initial_dir = current if os.path.isdir(current) else self.default_projects_base
        folder = filedialog.askdirectory(initialdir=initial_dir, mustexist=True)
        if folder:
            self.selected_base_path.set(folder)

    def create_new_folder(self):
        # The native directory chooser doesn't reliably expose a "Create Folder" button
        # on every platform/toolkit, so we build that flow explicitly: pick a parent, name it, create it.
        current = self.selected_base_path.get().strip()
        initial_dir = current if os.path.isdir(current) else self.default_projects_base
        parent_dir = filedialog.askdirectory(
            title=self.tr("new_folder_dialog_title"),
            initialdir=initial_dir,
            mustexist=True,
        )
        if not parent_dir:
            return

        folder_name = simpledialog.askstring(
            self.tr("new_folder_prompt_title"),
            self.tr("new_folder_prompt_msg"),
            parent=self,
        )
        if not folder_name or not folder_name.strip():
            return
        folder_name = folder_name.strip()

        new_path = os.path.join(parent_dir, folder_name)
        if os.path.exists(new_path):
            messagebox.showerror(self.tr("folder_exists_title"), self.tr("folder_exists_msg", path=new_path))
            return

        try:
            os.makedirs(new_path)
        except OSError as e:
            messagebox.showerror(self.tr("error_title"), self.tr("folder_error_msg", e=str(e)))
            return

        self.selected_base_path.set(new_path)
        self.log(self.tr("log_folder_created", path=new_path))

    def execute_automation(self):
        # 1. Validations — nothing is written to disk yet, this only reads the form
        profile_id = self.profile_id_entry.get().strip().lower()
        git_name = self.git_name_entry.get().strip()
        git_email = self.git_email_entry.get().strip()
        ssh_host = self.ssh_host_entry.get().strip()
        real_host = self.ssh_real_host_entry.get().strip()
        target_dir = self.selected_base_path.get().strip()
        provider = self.provider_menu.get()
        gen_ssh = self.gen_ssh_var.get()
        ssh_key_type = self.ssh_key_type_var.get() if gen_ssh else "ed25519"

        if not all([profile_id, git_name, git_email, ssh_host, real_host, target_dir]):
            messagebox.showerror(self.tr("incomplete_fields_title"), self.tr("incomplete_fields_msg"))
            return

        self.open_create_confirmation(profile_id, git_name, git_email, ssh_host, real_host, target_dir, provider, gen_ssh, ssh_key_type)

    def open_create_confirmation(self, profile_id, git_name, git_email, ssh_host, real_host, target_dir, provider, gen_ssh, ssh_key_type="ed25519"):
        dialog = ctk.CTkToplevel(self)
        dialog.title(self.tr("confirm_dialog_title"))
        dialog.geometry("480x480")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()

        frame = ctk.CTkFrame(dialog)
        frame.pack(fill="both", expand=True, padx=15, pady=15)

        title_lbl = ctk.CTkLabel(frame, text=self.tr("confirm_review_title"), font=ctk.CTkFont(size=UI.SIZE_LG, weight="bold"), wraplength=420, justify="left")
        title_lbl.pack(anchor="w", pady=(0, 10))

        gen_ssh_text = f"{self.tr('yes')} ({ssh_key_type.upper()})" if gen_ssh else self.tr("no")
        summary_text = "\n".join([
            self.tr("summary_profile_id", v=profile_id),
            self.tr("summary_folder", v=target_dir),
            self.tr("summary_name", v=git_name),
            self.tr("summary_email", v=git_email),
            self.tr("summary_provider", v=provider),
            self.tr("summary_ssh_alias", v=ssh_host),
            self.tr("summary_real_provider", v=real_host),
            self.tr("summary_gen_ssh", v=gen_ssh_text),
            self.tr("summary_secret_scan"),
        ])
        summary_lbl = ctk.CTkLabel(frame, text=summary_text, justify="left", anchor="w", wraplength=420)
        summary_lbl.pack(anchor="w", pady=(0, 15))

        hint_lbl = ctk.CTkLabel(
            frame,
            text=self.tr("confirm_hint"),
            text_color=UI.MUTED, justify="left", anchor="w", wraplength=420,
        )
        hint_lbl.pack(anchor="w", pady=(0, 15))

        def confirm_create():
            dialog.destroy()
            self.create_profile(profile_id, git_name, git_email, ssh_host, real_host, target_dir, provider, gen_ssh, ssh_key_type)

        confirm_btn = ctk.CTkButton(frame, text=self.tr("confirm_save_btn"), command=confirm_create)
        confirm_btn.pack(pady=(5, 5))

        cancel_btn = ctk.CTkButton(frame, text=self.tr("cancel_btn"), fg_color=UI.NEUTRAL_BTN, command=dialog.destroy)
        cancel_btn.pack(pady=5)

    def _ssh_keygen_cmd(self, key_type, key_path, email):
        cmd = ["ssh-keygen", "-t", key_type]
        if key_type == "rsa":
            cmd += ["-b", "4096"]
        elif key_type == "ecdsa":
            cmd += ["-b", "521"]
        cmd += ["-C", email, "-f", key_path, "-N", ""]  # No passphrase for automatic operation
        return cmd

    def _detect_ssh_key_type(self, pub_key_path):
        if not os.path.exists(pub_key_path):
            return ""
        try:
            with open(pub_key_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
        except OSError:
            return ""
        prefix = content.split(" ", 1)[0] if content else ""
        return self.SSH_KEY_TYPE_BY_PREFIX.get(prefix, "")

    @staticmethod
    def _to_gitconfig_path(path):
        """Git config values use backslash as an escape character, so an
        unescaped Windows path (C:\\Users\\...) written as a bare value
        makes git fail with 'bad config line N'. Forward slashes are safe
        on every platform (including Windows), so normalize to those."""
        return path.replace("\\", "/")

    # Matches the includeIf blocks this app writes; groups 1/3 are the literal
    # prefixes so only the gitdir and path VALUES get rewritten.
    _INCLUDE_IF_RE = re.compile(
        r'(\[includeIf[ \t]+"gitdir:)([^"\r\n]+)("\][ \t]*\r?\n[ \t]*path[ \t]*=[ \t]*)([^\r\n]+)'
    )

    def _repair_gitconfig_paths(self):
        """Entries written by versions before 1.1.0 on Windows contain raw
        backslashes (e.g. path = C:\\Users\\me/.gitconfig-x). Git reads '\\U' as
        an invalid escape and aborts with 'bad config line N', so the whole
        global config is unusable until they are fixed. Rewrite only those
        values with forward slashes; anything else in the file is untouched."""
        if not os.path.exists(self.gitconfig_path):
            return 0

        with open(self.gitconfig_path, "r", encoding="utf-8", newline="") as f:
            data = f.read()

        repaired = 0

        def fix(m):
            nonlocal repaired
            gitdir, path = m.group(2), m.group(4)
            if "\\" not in gitdir and "\\" not in path:
                return m.group(0)
            repaired += 1
            return (
                f"{m.group(1)}{self._to_gitconfig_path(gitdir)}"
                f"{m.group(3)}{self._to_gitconfig_path(path)}"
            )

        new_data = self._INCLUDE_IF_RE.sub(fix, data)
        if repaired:
            # newline="" writes the content verbatim (keeps whatever line
            # endings the file already had, no CRLF translation on Windows)
            with open(self.gitconfig_path, "w", encoding="utf-8", newline="") as f:
                f.write(new_data)
            self.log(self.tr("log_gitconfig_repaired", count=repaired))
        return repaired

    def create_profile(self, profile_id, git_name, git_email, ssh_host, real_host, target_dir, provider, gen_ssh, ssh_key_type="ed25519"):
        sub_gitconfig = os.path.expanduser(f"~/.gitconfig-{profile_id}")
        ssh_key_prefix = f"id_{ssh_key_type}_" if ssh_key_type != "rsa" else "id_rsa_"
        ssh_key_name = f"{ssh_key_prefix}{profile_id}"
        ssh_key_path = os.path.join(self.ssh_dir, ssh_key_name)

        try:
            self.log(self.tr("log_start", profile_id=profile_id))

            # A. Create Project Folder
            os.makedirs(target_dir, exist_ok=True)
            self.log(self.tr("log_folder_ready", target_dir=target_dir))

            # B. Create the sub-gitconfig file
            # newline="" forces plain LF line endings on every platform, matching
            # git's own convention and avoiding CRLF/LF mixing with the appends below
            with open(sub_gitconfig, "w", encoding="utf-8", newline="") as f:
                f.write(f"[user]\n\tname = {git_name}\n\temail = {git_email}\n")
            self.log(self.tr("log_gitconfig_written", path=sub_gitconfig))
            self._enable_secret_scan(sub_gitconfig)  # mandatory for every new profile
            self.log(self.tr("log_secret_scan_on"))

            # C. Register profile in main ~/.gitconfig using includeIf
            gitconfig_data = ""
            if os.path.exists(self.gitconfig_path):
                with open(self.gitconfig_path, "r", encoding="utf-8") as f:
                    gitconfig_data = f.read()

            # Backslashes are git-config escape characters, so raw Windows paths
            # (e.g. C:\Users\...) must be forward-slashed before being written as
            # config values, otherwise git fails with "bad config line N"
            cfg_target_dir = self._to_gitconfig_path(target_dir)
            cfg_sub_gitconfig = self._to_gitconfig_path(sub_gitconfig)
            include_block = f'\n[includeIf "gitdir:{cfg_target_dir}/"]\n\tpath = {cfg_sub_gitconfig}\n'

            # Use trailing slash check to match safely
            if f"gitdir:{cfg_target_dir}/" in gitconfig_data:
                self.log(self.tr("log_already_mapped"))
            else:
                with open(self.gitconfig_path, "a", encoding="utf-8", newline="") as f:
                    f.write(include_block)
                self.log(self.tr("log_include_added"))

            # D. Handle SSH Keys (if checked)
            pub_key_content = self.tr("no_ssh_key_generated")
            if gen_ssh:
                os.makedirs(self.ssh_dir, exist_ok=True)
                os.chmod(self.ssh_dir, 0o700)

                if os.path.exists(ssh_key_path):
                    self.log(self.tr("log_ssh_key_skip", name=ssh_key_name))
                else:
                    # Execute ssh-keygen with selected key type
                    self.log(self.tr("log_ssh_generating", type=ssh_key_type.upper(), email=git_email))
                    cmd = self._ssh_keygen_cmd(ssh_key_type, ssh_key_path, git_email)
                    # Run without prompting
                    subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
                    self.log(self.tr("log_ssh_created", path=ssh_key_path))

                # Read public key to show to the user
                pub_key_path = f"{ssh_key_path}.pub"
                if os.path.exists(pub_key_path):
                    with open(pub_key_path, "r") as pk_f:
                        pub_key_content = pk_f.read().strip()

                # E. Update SSH Config file (~/.ssh/config)
                ssh_config_block = (
                    f"\n# Perfil Autogenerado: {profile_id}\n"
                    f"Host {ssh_host}\n"
                    f"    HostName {real_host}\n"
                    f"    User git\n"
                    f"    IdentityFile {ssh_key_path}\n"
                    f"    IdentitiesOnly yes\n"
                )

                ssh_config_data = ""
                if os.path.exists(self.ssh_config_path):
                    with open(self.ssh_config_path, "r", encoding="utf-8") as f:
                        ssh_config_data = f.read()

                if f"Host {ssh_host}" in ssh_config_data:
                    self.log(self.tr("log_host_registered", host=ssh_host))
                else:
                    with open(self.ssh_config_path, "a", encoding="utf-8") as f:
                        f.write(ssh_config_block)
                    self.log(self.tr("log_ssh_mapping_saved"))

            # Show Success Summary
            self.log(self.tr("log_process_success"))

            # Create a simple scrollable window for the user to copy their SSH key easily
            self.show_ssh_copier(pub_key_content, profile_id, target_dir, ssh_host, real_host, provider)

            self.refresh_profile_list()

        except Exception as e:
            self.log(self.tr("log_process_error", e=str(e)))
            messagebox.showerror(self.tr("error_title"), self.tr("error_unexpected", e=str(e)))

    # ------------------------------------------------------------------
    # Profile listing & editing
    # ------------------------------------------------------------------

    def parse_profiles(self):
        """Scan ~/.gitconfig, ~/.gitconfig-<id> and ~/.ssh/config to build the list of configured profiles."""
        profiles = {}

        # Heal entries left behind by older Windows builds before reading them,
        # so the list below (and git itself) sees valid forward-slash paths.
        self._repair_gitconfig_paths()

        if os.path.exists(self.gitconfig_path):
            with open(self.gitconfig_path, "r", encoding="utf-8") as f:
                gitconfig_data = f.read()

            include_pattern = r'\[includeIf\s+"gitdir:(?P<dir>[^"]+?)/?"\][ \t]*\n[ \t]*path[ \t]*=[ \t]*(?P<path>[^\r\n]+)'
            for m in re.finditer(include_pattern, gitconfig_data):
                target_dir = m.group("dir")
                cfg_path = os.path.expanduser(m.group("path").strip())
                basename = os.path.basename(cfg_path)
                prefix = ".gitconfig-"
                profile_id = basename[len(prefix):] if basename.startswith(prefix) else basename
                profiles[profile_id] = {
                    "id": profile_id,
                    "target_dir": target_dir,
                    "gitconfig_path": cfg_path,
                    "name": "",
                    "email": "",
                    "ssh_host": "",
                    "real_host": "",
                    "ssh_key_path": "",
                    "ssh_key_type": "",
                }

        for info in profiles.values():
            if os.path.exists(info["gitconfig_path"]):
                with open(info["gitconfig_path"], "r", encoding="utf-8") as f:
                    sub_data = f.read()
                m_name = re.search(r'name\s*=\s*(.+)', sub_data)
                m_email = re.search(r'email\s*=\s*(.+)', sub_data)
                if m_name:
                    info["name"] = m_name.group(1).strip()
                if m_email:
                    info["email"] = m_email.group(1).strip()
                m_hooks = re.search(r'hooksPath\s*=\s*(.+)', sub_data)
                info["secret_scan"] = bool(m_hooks) and (
                    m_hooks.group(1).strip().strip('"') == self._to_gitconfig_path(gitleaks_paths()["hooks"]))

        if os.path.exists(self.ssh_config_path):
            with open(self.ssh_config_path, "r", encoding="utf-8") as f:
                ssh_data = f.read()

            pattern = (
                r"# Perfil Autogenerado:[ \t]*(?P<id>\S+)[ \t]*\n"
                r"Host[ \t]+(?P<host>\S+)[ \t]*\n"
                r"[ \t]*HostName[ \t]+(?P<real_host>\S+)[ \t]*\n"
                r"[ \t]*User[ \t]+\S+[ \t]*\n"
                r"[ \t]*IdentityFile[ \t]+(?P<key>\S+)"
            )
            for m in re.finditer(pattern, ssh_data):
                pid = m.group("id")
                if pid in profiles:
                    profiles[pid]["ssh_host"] = m.group("host")
                    profiles[pid]["real_host"] = m.group("real_host")
                    profiles[pid]["ssh_key_path"] = m.group("key")
                    profiles[pid]["ssh_key_type"] = self._detect_ssh_key_type(f"{m.group('key')}.pub")

        return sorted(profiles.values(), key=lambda p: p["id"])

    def _find_orphan_ssh_host_blocks(self, active_ids):
        """'# Perfil Autogenerado: <id>' Host blocks in ~/.ssh/config whose id is no longer
        in ~/.gitconfig — e.g. the includeIf was removed by hand, or the profile was deleted
        before this app cleaned up its own SSH block. Also returns every key path referenced
        by ANY block (active or orphan), so loose-key scanning below doesn't double-report them."""
        orphans, referenced_key_paths = [], set()
        if not os.path.exists(self.ssh_config_path):
            return orphans, referenced_key_paths

        with open(self.ssh_config_path, "r", encoding="utf-8") as f:
            ssh_data = f.read()

        block_pattern = (
            r"\n?# Perfil Autogenerado:[ \t]*(?P<id>\S+)[ \t]*\n"
            r"Host[ \t]+(?P<host>\S+)[ \t]*\n"
            r"[ \t]*HostName[ \t]+(?P<real_host>\S+)[ \t]*\n"
            r"[ \t]*User[ \t]+\S+[ \t]*\n"
            r"[ \t]*IdentityFile[ \t]+(?P<key>\S+)[ \t]*\n"
            r"[ \t]*IdentitiesOnly[ \t]+\S+[ \t]*\n?"
        )
        for m in re.finditer(block_pattern, ssh_data):
            referenced_key_paths.add(m.group("key"))
            if m.group("id") in active_ids:
                continue
            key_path = m.group("key")
            orphans.append({
                "kind": "block",
                "label": f"{m.group('id')} ({m.group('host')})",
                "block_text": m.group(0),
                "priv_path": key_path,
                "pub_path": f"{key_path}.pub",
            })
        return orphans, referenced_key_paths

    def _find_loose_orphan_ssh_keys(self, referenced_key_paths):
        """SSH key pairs in ~/.ssh named like this app's own keys (id_<type>_<profile_id>)
        that aren't referenced by ANY Host block — typically left behind by deleting a
        profile without checking 'also delete the SSH key'."""
        if not os.path.isdir(self.ssh_dir):
            return []

        type_pattern = "|".join(re.escape(t) for t in self.SSH_KEY_TYPES)
        name_re = re.compile(rf"^id_(?:{type_pattern})_.+$")

        loose = []
        for entry in sorted(os.listdir(self.ssh_dir)):
            if entry.endswith(".pub") or not name_re.match(entry):
                continue
            priv_path = os.path.join(self.ssh_dir, entry)
            if priv_path in referenced_key_paths or not os.path.isfile(priv_path):
                continue
            pub_path = f"{priv_path}.pub"
            loose.append({
                "kind": "key",
                "label": entry,
                "block_text": "",
                "priv_path": priv_path,
                "pub_path": pub_path if os.path.isfile(pub_path) else "",
            })
        return loose

    def find_orphan_ssh_entries(self):
        """Combines orphaned ~/.ssh/config Host blocks (dead profile references, possibly
        with dangling IdentityFile paths) and loose key files with no Host block at all."""
        active_ids = {p["id"] for p in self.parse_profiles()}
        block_orphans, referenced_key_paths = self._find_orphan_ssh_host_blocks(active_ids)
        return block_orphans + self._find_loose_orphan_ssh_keys(referenced_key_paths)

    def _remove_ssh_config_block(self, block_text):
        with open(self.ssh_config_path, "r", encoding="utf-8") as f:
            data = f.read()
        new_data = data.replace(block_text, "\n", 1) if block_text in data else data
        if new_data != data:
            with open(self.ssh_config_path, "w", encoding="utf-8") as f:
                f.write(new_data)

    def open_orphan_cleanup_dialog(self):
        try:
            orphans = self.find_orphan_ssh_entries()
        except OSError as e:
            messagebox.showerror(self.tr("orphan_scan_error_title"), self.tr("orphan_scan_error_msg", e=str(e)))
            return

        if not orphans:
            messagebox.showinfo(self.tr("orphan_none_title"), self.tr("orphan_none_msg"))
            return

        dialog = ctk.CTkToplevel(self)
        dialog.title(self.tr("orphan_dialog_title"))
        dialog.geometry("460x420")
        dialog.transient(self)
        dialog.grab_set()

        frame = ctk.CTkFrame(dialog)
        frame.pack(fill="both", expand=True, padx=15, pady=15)

        warn_lbl = ctk.CTkLabel(frame, text=self.tr("orphan_warn"), justify="left", anchor="w", wraplength=420)
        warn_lbl.pack(anchor="w", pady=(0, 10))

        list_frame = ctk.CTkScrollableFrame(frame, height=220)
        list_frame.pack(fill="both", expand=True, pady=(0, 10))

        item_vars = []
        for orphan in orphans:
            label = orphan["label"] if orphan["pub_path"] or orphan["kind"] == "block" else orphan["label"] + self.tr("orphan_item_no_pub")
            var = ctk.BooleanVar(value=True)
            chk = ctk.CTkCheckBox(list_frame, text=label, variable=var)
            chk.pack(anchor="w", pady=3, padx=5)
            item_vars.append((var, orphan))

        def confirm_delete():
            selected = [orphan for var, orphan in item_vars if var.get()]
            if not selected:
                messagebox.showinfo(self.tr("orphan_none_selected_title"), self.tr("orphan_none_selected_msg"), parent=dialog)
                return

            deleted = 0
            for orphan in selected:
                try:
                    if orphan["kind"] == "block":
                        self._remove_ssh_config_block(orphan["block_text"])
                    for path in (orphan["priv_path"], orphan["pub_path"]):
                        if path and os.path.exists(path):
                            os.remove(path)
                    self.log(self.tr("log_orphan_removed", name=orphan["label"]))
                    deleted += 1
                except OSError as e:
                    messagebox.showerror(
                        self.tr("orphan_delete_error_title"),
                        self.tr("orphan_delete_error_msg", name=orphan["label"], e=str(e)),
                        parent=dialog,
                    )

            dialog.destroy()
            if deleted:
                messagebox.showinfo(self.tr("orphan_done_title"), self.tr("orphan_done_msg", n=deleted))

        confirm_btn = ctk.CTkButton(frame, text=self.tr("orphan_confirm_btn"), fg_color=UI.DANGER_BG, hover_color=UI.DANGER_HOVER, command=confirm_delete)
        confirm_btn.pack(pady=(5, 5))

        cancel_btn = ctk.CTkButton(frame, text=self.tr("cancel_btn"), fg_color=UI.NEUTRAL_BTN, command=dialog.destroy)
        cancel_btn.pack(pady=5)

    def refresh_profile_list(self):
        for widget in self.profiles_scroll.winfo_children():
            widget.destroy()

        profiles = self.parse_profiles()
        self.refresh_clone_profiles()

        if not profiles:
            empty_lbl = ctk.CTkLabel(self.profiles_scroll, text=self.tr("list_empty"), font=ctk.CTkFont(size=UI.SIZE_SECTION, weight="bold"))
            empty_lbl.pack(padx=10, pady=(60, 6))
            hint_lbl = ctk.CTkLabel(self.profiles_scroll, text=self.tr("list_empty_hint"), text_color=UI.MUTED, justify="center")
            hint_lbl.pack(padx=10, pady=(0, 14))
            create_btn = ctk.CTkButton(self.profiles_scroll, text=self.tr("list_empty_btn"), command=lambda: self.tabview.set(self.TAB_CREATE))
            create_btn.pack()
            return

        for profile in profiles:
            self._create_profile_card(self.profiles_scroll, profile)
        if hasattr(self, "log_box"):  # not while the window is still being built
            self._render_notice()

    def _get_provider_emoji(self, real_host):
        """Get emoji for provider based on real_host."""
        host_lower = real_host.lower() if real_host else ""
        if "github.com" in host_lower:
            return "🐙"
        elif "gitlab" in host_lower:
            return "🦊"
        elif "bitbucket" in host_lower:
            return "🪣"
        elif "azure" in host_lower or "dev.azure" in host_lower:
            return "☁️"
        else:
            return "🔗"

    def _create_profile_card(self, parent, profile):
        """Create a visual card for a profile."""
        # Main card frame with border effect using bg frame
        card_bg = ctk.CTkFrame(parent, fg_color=("gray95", "gray15"), corner_radius=8)
        card_bg.pack(fill="x", padx=8, pady=6)

        card = ctk.CTkFrame(card_bg, corner_radius=6)
        card.pack(fill="x", padx=1, pady=1)

        # Top bar with profile name and provider emoji
        top_bar = ctk.CTkFrame(card, fg_color=("gray85", "gray25"), corner_radius=6)
        top_bar.pack(fill="x", padx=12, pady=(12, 6))

        provider_emoji = self._get_provider_emoji(profile["real_host"])
        profile_title = f"{provider_emoji} {profile['id'].upper()}"
        title_lbl = ctk.CTkLabel(top_bar, text=profile_title, font=ctk.CTkFont(size=UI.SIZE_LABEL_SM, weight="bold"))
        title_lbl.pack(side="left", padx=(8, 4), pady=8)

        # Status badge
        ssh_status = "✅" if profile.get("ssh_key_path") else "⚠️"
        status_lbl = ctk.CTkLabel(top_bar, text=ssh_status, font=ctk.CTkFont(size=UI.SIZE_HELP))
        status_lbl.pack(side="right", padx=8, pady=8)

        # Details section
        name_text = profile["name"] or self.tr("list_no_name")
        email_text = profile["email"] or self.tr("list_no_email")

        details_text = f"{name_text}\n{email_text}"
        details_lbl = ctk.CTkLabel(
            card,
            text=details_text,
            justify="left",
            anchor="w",
            font=ctk.CTkFont(size=UI.SIZE_HELP),
        )
        details_lbl.pack(anchor="w", padx=12, pady=(0, 6))

        # Folder path
        folder_lbl = ctk.CTkLabel(
            card,
            text=f"📁  {profile['target_dir']}",
            justify="left",
            anchor="w",
            text_color=UI.MUTED,
            font=ctk.CTkFont(size=UI.SIZE_HELP),
            wraplength=400,
        )
        folder_lbl.pack(anchor="w", padx=12, pady=(0, 6))

        # SSH info if available
        if profile["ssh_host"]:
            ssh_text = f"🔑  {profile['ssh_host']} → {profile['real_host']}"
            ssh_lbl = ctk.CTkLabel(
                card,
                text=ssh_text,
                justify="left",
                anchor="w",
                text_color=UI.MUTED,
                font=ctk.CTkFont(size=UI.SIZE_HELP),
                wraplength=400,
            )
            ssh_lbl.pack(anchor="w", padx=12, pady=(0, 6))

        # Secret protection (gitleaks): always on; profiles from older versions get an "Enable" button.
        scan_row = ctk.CTkFrame(card, fg_color="transparent")
        scan_row.pack(fill="x", padx=12, pady=(0, 2))
        scan_on = profile.get("secret_scan")
        ctk.CTkLabel(
            scan_row, text=self.tr("card_secret_scan_on" if scan_on else "card_secret_scan_missing"),
            text_color=UI.SUCCESS if scan_on else UI.WARNING, font=ctk.CTkFont(size=UI.SIZE_HELP),
        ).pack(side="left")
        if not scan_on:
            ctk.CTkButton(
                scan_row, text=self.tr("card_secret_scan_enable"), width=80, height=22,
                font=ctk.CTkFont(size=UI.SIZE_HELP), command=lambda p=profile: self.enable_secret_scan_for([p]),
            ).pack(side="left", padx=(10, 0))

        # Action buttons
        button_frame = ctk.CTkFrame(card, fg_color="transparent")
        button_frame.pack(fill="x", padx=12, pady=(6, 12))

        edit_btn = ctk.CTkButton(
            button_frame,
            text=self.tr("edit_row_btn"),
            width=110,
            font=ctk.CTkFont(size=UI.SIZE_HELP),
            command=lambda p=profile: self.open_edit_dialog(p),
        )
        edit_btn.pack(side="left", padx=(0, 6))

        delete_btn = ctk.CTkButton(
            button_frame,
            text=self.tr("delete_row_btn"),
            width=110,
            font=ctk.CTkFont(size=UI.SIZE_HELP),
            fg_color=UI.DANGER_BG,
            hover_color=UI.DANGER_HOVER,
            command=lambda p=profile: self.open_delete_dialog(p),
        )
        delete_btn.pack(side="left")

    def open_edit_dialog(self, profile):
        dialog = ctk.CTkToplevel(self)
        dialog.title(self.tr("edit_dialog_title", id=profile['id']))
        dialog.geometry("480x730")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()

        form = ctk.CTkFrame(dialog)
        form.pack(fill="both", expand=True, padx=15, pady=15)

        id_lbl = ctk.CTkLabel(form, text=self.tr("edit_profile_label", id=profile['id']), font=ctk.CTkFont(size=UI.SIZE_LG, weight="bold"))
        id_lbl.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 5))

        dir_lbl = ctk.CTkLabel(form, text=self.tr("edit_folder_label", dir=profile['target_dir']), text_color=UI.MUTED)
        dir_lbl.grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 15))

        ctk.CTkLabel(form, text=self.tr("edit_name_label")).grid(row=2, column=0, columnspan=2, sticky="w", pady=(5, 0))
        name_entry = ctk.CTkEntry(form, width=380)
        name_entry.insert(0, profile["name"])
        name_entry.grid(row=3, column=0, columnspan=2, sticky="w", pady=5)

        ctk.CTkLabel(form, text=self.tr("edit_email_label")).grid(row=4, column=0, columnspan=2, sticky="w", pady=(5, 0))
        email_entry = ctk.CTkEntry(form, width=380)
        email_entry.insert(0, profile["email"])
        email_entry.grid(row=5, column=0, columnspan=2, sticky="w", pady=5)

        ctk.CTkLabel(form, text=self.tr("edit_ssh_host_label")).grid(row=6, column=0, columnspan=2, sticky="w", pady=(5, 0))
        ssh_host_entry = ctk.CTkEntry(form, width=380)
        ssh_host_entry.insert(0, profile["ssh_host"])
        ssh_host_entry.grid(row=7, column=0, columnspan=2, sticky="w", pady=5)

        ctk.CTkLabel(form, text=self.tr("edit_real_host_label")).grid(row=8, column=0, columnspan=2, sticky="w", pady=(5, 0))
        real_host_entry = ctk.CTkEntry(form, width=380)
        real_host_entry.insert(0, profile["real_host"])
        real_host_entry.grid(row=9, column=0, columnspan=2, sticky="w", pady=5)

        if not profile["ssh_key_path"]:
            no_ssh_placeholder = self.tr("edit_no_ssh_placeholder")
            ssh_host_entry.configure(state="disabled", placeholder_text=no_ssh_placeholder)
            real_host_entry.configure(state="disabled", placeholder_text=no_ssh_placeholder)

        ctk.CTkLabel(form, text=self.tr("edit_key_type_label")).grid(row=10, column=0, columnspan=2, sticky="w", pady=(15, 0))

        key_type_var = ctk.StringVar(value=profile["ssh_key_type"] or self.SSH_KEY_TYPES[0])
        key_type_menu = ctk.CTkOptionMenu(form, values=self.SSH_KEY_TYPES, variable=key_type_var, width=150)
        key_type_menu.grid(row=11, column=0, sticky="w", pady=5)

        rotate_btn = ctk.CTkButton(
            form, text=self.tr("edit_rotate_key_btn"), width=220, fg_color=UI.CAUTION_BG, hover_color=UI.CAUTION_HOVER,
            command=lambda: self.rotate_ssh_key(profile, key_type_var.get(), dialog),
        )
        rotate_btn.grid(row=11, column=1, sticky="e", pady=5)

        rotate_hint_lbl = ctk.CTkLabel(
            form, text=self.tr("edit_rotate_hint"), text_color=UI.MUTED, justify="left", anchor="w", wraplength=420,
        )
        rotate_hint_lbl.grid(row=12, column=0, columnspan=2, sticky="w", pady=(0, 10))

        if not profile["ssh_key_path"]:
            key_type_menu.configure(state="disabled")
            rotate_btn.configure(state="disabled")

        def copy_pub_key():
            pub_key_path = f"{profile['ssh_key_path']}.pub"
            try:
                with open(pub_key_path, "r", encoding="utf-8") as f:
                    pub_key = f.read().strip()
            except OSError as e:
                messagebox.showerror(self.tr("error_title"), self.tr("edit_copy_pubkey_error_msg", e=str(e)), parent=dialog)
                return
            self.clipboard_clear()
            self.clipboard_append(pub_key)
            self.log(self.tr("log_edit_pubkey_copied", id=profile['id']))
            messagebox.showinfo(self.tr("copier_copied_title"), self.tr("copier_copied_msg"), parent=dialog)

        copy_pubkey_btn = ctk.CTkButton(form, text=self.tr("edit_copy_pubkey_btn"), command=copy_pub_key)
        copy_pubkey_btn.grid(row=13, column=0, columnspan=2, pady=(0, 10))

        if not profile["ssh_key_path"]:
            copy_pubkey_btn.configure(state="disabled")

        def save_changes():
            new_name = name_entry.get().strip()
            new_email = email_entry.get().strip()
            new_ssh_host = ssh_host_entry.get().strip()
            new_real_host = real_host_entry.get().strip()

            if not new_name or not new_email:
                messagebox.showerror(self.tr("edit_incomplete_title"), self.tr("edit_incomplete_msg"), parent=dialog)
                return

            try:
                self.save_profile_edit(profile, new_name, new_email, new_ssh_host, new_real_host)
            except Exception as e:
                messagebox.showerror(self.tr("error_title"), self.tr("edit_save_error_msg", e=str(e)), parent=dialog)
                return

            dialog.destroy()
            self.refresh_profile_list()
            messagebox.showinfo(self.tr("edit_updated_title"), self.tr("edit_updated_msg", id=profile['id']))

        save_btn = ctk.CTkButton(form, text=self.tr("edit_save_btn"), command=save_changes)
        save_btn.grid(row=14, column=0, columnspan=2, pady=(20, 5))

        cancel_btn = ctk.CTkButton(form, text=self.tr("cancel_btn"), fg_color=UI.NEUTRAL_BTN, command=dialog.destroy)
        cancel_btn.grid(row=15, column=0, columnspan=2, pady=5)

    def save_profile_edit(self, profile, new_name, new_email, new_ssh_host, new_real_host):
        # Update only name/email in the sub-gitconfig; other keys (e.g. core.hooksPath for secret protection) stay.
        for key, value in (("user.name", new_name), ("user.email", new_email)):
            subprocess.run(["git", "config", "--file", profile["gitconfig_path"], key, value],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        self.log(self.tr("log_edit_git_updated", id=profile['id'], path=profile['gitconfig_path']))

        # Update the SSH config block, if this profile has one
        if profile["ssh_key_path"] and os.path.exists(self.ssh_config_path):
            with open(self.ssh_config_path, "r", encoding="utf-8") as f:
                ssh_data = f.read()

            pattern = (
                r"(# Perfil Autogenerado:[ \t]*" + re.escape(profile["id"]) + r"[ \t]*\n"
                r"Host[ \t]+)\S+([ \t]*\n"
                r"[ \t]*HostName[ \t]+)\S+([ \t]*\n"
                r"[ \t]*User[ \t]+\S+[ \t]*\n"
                r"[ \t]*IdentityFile[ \t]+\S+[ \t]*\n"
                r"[ \t]*IdentitiesOnly[ \t]+\S+[ \t]*\n)"
            )

            def replace_block(m):
                return f"{m.group(1)}{new_ssh_host}{m.group(2)}{new_real_host}{m.group(3)}"

            new_ssh_data, count = re.subn(pattern, replace_block, ssh_data)
            if count:
                with open(self.ssh_config_path, "w", encoding="utf-8") as f:
                    f.write(new_ssh_data)
                self.log(self.tr("log_edit_ssh_updated", id=profile['id'], host=new_ssh_host, real_host=new_real_host))
            else:
                self.log(self.tr("log_edit_ssh_not_found", id=profile['id']))

    @staticmethod
    def _backup_key_files(key_path):
        backups = {}
        for path in (key_path, f"{key_path}.pub"):
            if os.path.exists(path):
                backup_path = f"{path}.bak-rotate"
                os.replace(path, backup_path)
                backups[path] = backup_path
        return backups

    @staticmethod
    def _restore_key_backups(backups):
        for original, backup_path in backups.items():
            if os.path.exists(backup_path):
                os.replace(backup_path, original)

    @staticmethod
    def _discard_key_backups(backups):
        for backup_path in backups.values():
            if os.path.exists(backup_path):
                os.remove(backup_path)

    def _update_ssh_identity_file(self, profile_id, new_key_path):
        with open(self.ssh_config_path, "r", encoding="utf-8") as f:
            ssh_data = f.read()

        pattern = (
            r"(# Perfil Autogenerado:[ \t]*" + re.escape(profile_id) + r"[ \t]*\n"
            r"Host[ \t]+\S+[ \t]*\n"
            r"[ \t]*HostName[ \t]+\S+[ \t]*\n"
            r"[ \t]*User[ \t]+\S+[ \t]*\n"
            r"[ \t]*IdentityFile[ \t]+)\S+([ \t]*\n)"
        )
        new_ssh_data, count = re.subn(pattern, lambda m: f"{m.group(1)}{new_key_path}{m.group(2)}", ssh_data)
        if not count:
            raise RuntimeError(self.tr("edit_rotate_ssh_block_not_found"))

        with open(self.ssh_config_path, "w", encoding="utf-8") as f:
            f.write(new_ssh_data)

    def _generate_rotated_key(self, profile, new_type, new_key_path):
        self.log(self.tr("log_ssh_generating", type=new_type.upper(), email=profile["email"]))
        cmd = self._ssh_keygen_cmd(new_type, new_key_path, profile["email"])
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        self._update_ssh_identity_file(profile["id"], new_key_path)
        with open(f"{new_key_path}.pub", "r", encoding="utf-8") as pk_f:
            return pk_f.read().strip()

    def rotate_ssh_key(self, profile, new_type, parent_dialog=None):
        """Regenerate the SSH key for a profile with the chosen algorithm, in place.

        Renames the old key aside instead of deleting it outright, so a failed
        ssh-keygen/config update can be rolled back without leaving the profile keyless.
        """
        owner = parent_dialog or self

        if not profile["ssh_key_path"]:
            messagebox.showerror(self.tr("error_title"), self.tr("edit_rotate_no_key_msg"), parent=owner)
            return

        if not messagebox.askyesno(
            self.tr("edit_rotate_confirm_title"),
            self.tr("edit_rotate_confirm_msg", id=profile['id'], type=new_type.upper()),
            parent=owner,
        ):
            return

        new_key_path = os.path.join(self.ssh_dir, f"id_{new_type}_{profile['id']}")
        backups = self._backup_key_files(profile["ssh_key_path"])

        try:
            new_pub_key = self._generate_rotated_key(profile, new_type, new_key_path)
        except Exception as e:
            for path in (new_key_path, f"{new_key_path}.pub"):
                if os.path.exists(path):
                    os.remove(path)
            self._restore_key_backups(backups)
            self.log(self.tr("log_rotate_error", id=profile['id'], e=str(e)))
            messagebox.showerror(self.tr("error_title"), self.tr("edit_rotate_error_msg", e=str(e)), parent=owner)
            return

        self._discard_key_backups(backups)
        self.log(self.tr("log_rotate_done", id=profile['id'], type=new_type.upper(), path=new_key_path))

        if parent_dialog is not None:
            parent_dialog.destroy()
        self.refresh_profile_list()
        self.show_ssh_copier(new_pub_key, profile['id'], profile['target_dir'], profile['ssh_host'], profile['real_host'])
        messagebox.showinfo(self.tr("edit_rotate_done_title"), self.tr("edit_rotate_done_msg", id=profile['id']))

    def open_delete_dialog(self, profile):
        dialog = ctk.CTkToplevel(self)
        dialog.title(self.tr("delete_dialog_title", id=profile['id']))
        dialog.geometry("460x440")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()

        frame = ctk.CTkFrame(dialog)
        frame.pack(fill="both", expand=True, padx=15, pady=15)

        warn_lbl = ctk.CTkLabel(
            frame,
            text=self.tr("delete_warn", id=profile['id']),
            font=ctk.CTkFont(size=UI.SIZE_LG, weight="bold"),
            wraplength=400,
            justify="left",
        )
        warn_lbl.pack(anchor="w", pady=(0, 10))

        details = [self.tr("delete_item_includeif"), self.tr("delete_item_file", path=profile['gitconfig_path'])]
        if profile["ssh_key_path"]:
            details.append(self.tr("delete_item_ssh_block", host=profile['ssh_host']))
        detail_lbl = ctk.CTkLabel(frame, text=self.tr("delete_will_remove") + "\n" + "\n".join(details), justify="left", anchor="w", wraplength=400)
        detail_lbl.pack(anchor="w", pady=(0, 10))

        keep_lbl = ctk.CTkLabel(
            frame,
            text=self.tr("delete_keep_folder", dir=profile['target_dir']),
            text_color=UI.MUTED, justify="left", anchor="w", wraplength=400,
        )
        keep_lbl.pack(anchor="w", pady=(0, 15))

        delete_key_var = ctk.BooleanVar(value=False)
        if profile["ssh_key_path"]:
            key_chk = ctk.CTkCheckBox(
                frame,
                text=self.tr("delete_key_checkbox", name=os.path.basename(profile['ssh_key_path'])),
                variable=delete_key_var,
            )
            key_chk.pack(anchor="w", pady=(0, 15))

        def confirm_delete():
            try:
                self.delete_profile(profile, delete_ssh_key=delete_key_var.get())
            except Exception as e:
                messagebox.showerror(self.tr("error_title"), self.tr("delete_error_msg", e=str(e)), parent=dialog)
                return
            dialog.destroy()
            self.refresh_profile_list()
            messagebox.showinfo(self.tr("delete_done_title"), self.tr("delete_done_msg", id=profile['id']))

        delete_btn = ctk.CTkButton(frame, text=self.tr("delete_confirm_btn"), fg_color=UI.DANGER_BG, hover_color=UI.DANGER_HOVER, command=confirm_delete)
        delete_btn.pack(pady=(5, 5))

        cancel_btn = ctk.CTkButton(frame, text=self.tr("cancel_btn"), fg_color=UI.NEUTRAL_BTN, command=dialog.destroy)
        cancel_btn.pack(pady=5)

    def delete_profile(self, profile, delete_ssh_key=False):
        # 1. Remove the sub-gitconfig file
        if os.path.exists(profile["gitconfig_path"]):
            os.remove(profile["gitconfig_path"])
            self.log(self.tr("log_del_removed_file", id=profile['id'], path=profile['gitconfig_path']))

        # 2. Remove the includeIf block from ~/.gitconfig
        if os.path.exists(self.gitconfig_path):
            with open(self.gitconfig_path, "r", encoding="utf-8") as f:
                gitconfig_data = f.read()

            include_pattern = (
                r"\n?\[includeIf[ \t]+\"gitdir:" + re.escape(profile["target_dir"]) + r"/?\"\][ \t]*\n"
                r"[ \t]*path[ \t]*=[ \t]*" + re.escape(profile["gitconfig_path"]) + r"[ \t]*\n?"
            )
            new_gitconfig_data, count = re.subn(include_pattern, "\n", gitconfig_data, count=1)
            if count:
                # newline="" keeps plain LF endings (gitconfig_data was read with
                # universal newlines, so it's already normalized to \n here)
                with open(self.gitconfig_path, "w", encoding="utf-8", newline="") as f:
                    f.write(new_gitconfig_data)
                self.log(self.tr("log_del_includeif_removed", id=profile['id']))
            else:
                self.log(self.tr("log_del_includeif_not_found", id=profile['id']))

        # 3. Remove the SSH config block, if this profile had one
        if profile["ssh_key_path"] and os.path.exists(self.ssh_config_path):
            with open(self.ssh_config_path, "r", encoding="utf-8") as f:
                ssh_data = f.read()

            ssh_pattern = (
                r"\n?# Perfil Autogenerado:[ \t]*" + re.escape(profile["id"]) + r"[ \t]*\n"
                r"Host[ \t]+" + re.escape(profile["ssh_host"]) + r"[ \t]*\n"
                r"[ \t]*HostName[ \t]+" + re.escape(profile["real_host"]) + r"[ \t]*\n"
                r"[ \t]*User[ \t]+\S+[ \t]*\n"
                r"[ \t]*IdentityFile[ \t]+" + re.escape(profile["ssh_key_path"]) + r"[ \t]*\n"
                r"[ \t]*IdentitiesOnly[ \t]+\S+[ \t]*\n?"
            )
            new_ssh_data, count = re.subn(ssh_pattern, "\n", ssh_data, count=1)
            if count:
                with open(self.ssh_config_path, "w", encoding="utf-8") as f:
                    f.write(new_ssh_data)
                self.log(self.tr("log_del_ssh_removed", id=profile['id']))
            else:
                self.log(self.tr("log_del_ssh_not_found", id=profile['id']))

        # 4. Optionally remove the SSH key files themselves
        if delete_ssh_key and profile["ssh_key_path"]:
            for key_file in (profile["ssh_key_path"], f"{profile['ssh_key_path']}.pub"):
                if os.path.exists(key_file):
                    os.remove(key_file)
            self.log(self.tr("log_del_key_removed", id=profile['id']))

        self.log(self.tr("log_del_done", id=profile['id']))

    def build_usage_guide(self, provider, ssh_host, real_host, profile_id, target_dir, clone_example):
        test_note = self.PROVIDER_TEST_NOTES.get(provider, self.DEFAULT_TEST_NOTE)
        return (
            self.tr("guide_header", profile_id=profile_id)
            + self.tr("guide_intro", target_dir=target_dir, ssh_host=ssh_host, real_host=real_host)
            + self.tr("guide_clone", clone_example=clone_example, ssh_host=ssh_host)
            + self.tr("guide_pushpull", ssh_host=ssh_host)
            + self.tr("guide_existing", real_host=real_host, ssh_host=ssh_host)
            + self.tr("guide_test", ssh_host=ssh_host, test_note=test_note)
        )

    def show_ssh_copier(self, ssh_key, profile, folder, host, real_host="", provider=None):
        provider = provider or self.OTHER_PROVIDER_LABEL
        copier = ctk.CTkToplevel(self)
        copier.title(self.tr("copier_dialog_title"))
        copier.geometry("640x680")
        copier.resizable(False, False)
        copier.transient(self)
        copier.grab_set()

        lbl = ctk.CTkLabel(copier, text=self.tr("copier_header"), font=ctk.CTkFont(size=UI.SIZE_XL, weight="bold"))
        lbl.pack(pady=(15, 5))

        clone_template = self.PROVIDER_CLONE_EXAMPLES.get(provider, self.DEFAULT_CLONE_EXAMPLE)
        clone_example = clone_template.format(host=host)

        key_lbl = ctk.CTkLabel(copier, text=self.tr("copier_key_label", provider=provider))
        key_lbl.pack(padx=20, pady=(5, 0), anchor="w")

        # Text Box to easily copy SSH key
        ssh_txt = ctk.CTkTextbox(copier, height=100, width=600)
        ssh_txt.pack(padx=20, pady=10)
        ssh_txt.insert("0.0", ssh_key)

        def copy_to_clipboard():
            self.clipboard_clear()
            self.clipboard_append(ssh_key)
            messagebox.showinfo(self.tr("copier_copied_title"), self.tr("copier_copied_msg"))

        copy_btn = ctk.CTkButton(copier, text=self.tr("copier_copy_btn"), command=copy_to_clipboard)
        copy_btn.pack(pady=(0, 10))

        # Personalized guide: clone, push/pull and connection testing for this profile/provider
        guide_lbl = ctk.CTkLabel(copier, text=self.tr("copier_guide_label"), font=ctk.CTkFont(size=UI.SIZE_SECTION, weight="bold"))
        guide_lbl.pack(padx=20, pady=(5, 0), anchor="w")

        guide_text = self.build_usage_guide(provider, host, real_host, profile, folder, clone_example)
        guide_box = ctk.CTkTextbox(copier, height=280, width=600, wrap="word")
        guide_box.pack(padx=20, pady=10)
        guide_box.insert("0.0", guide_text)
        guide_box.configure(state="disabled")

        close_btn = ctk.CTkButton(copier, text=self.tr("copier_close_btn"), fg_color=UI.NEUTRAL_BTN, command=copier.destroy)
        close_btn.pack(pady=(0, 10))


if __name__ == "__main__":
    app = GitSSHAutomationApp()
    app.mainloop()
