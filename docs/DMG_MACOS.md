# Cómo se genera el `.dmg` de macOS (receta reutilizable)

Receta para empaquetar **cualquier app Python con PyInstaller** como `.dmg` y publicarla en un
GitHub Release desde CI. Es lo que hace este repo (`build.py` + `.github/workflows/build.yml`);
la misma idea se usa en `matematicas-teacher` (ahí con Tauri + `create-dmg`).

## Reglas que no se pueden saltar

1. **Solo se construye en macOS.** PyInstaller no hace cross-compile y `hdiutil`/`codesign`
   solo existen en Mac. En CI: runner `macos-latest`, nunca Linux.
2. **Sin certificado de Apple Developer** (99 USD/año) no hay notarización: se firma
   *ad-hoc* y el usuario autoriza la app una vez (ver README, notas de macOS).
3. **Sin hardened runtime** con firma ad-hoc: macOS rechaza cargar librerías firmadas
   ad-hoc bajo hardened runtime (Team IDs distintos). No pases `--options runtime`.
4. **El release debe llevar un solo archivo de macOS: el `.dmg`.** Ver "Trampa" abajo.

## Pasos (en `build.py`, rama `Darwin`)

1. **PyInstaller en modo `--onedir --windowed`** con `--icon assets/icon.icns`. En macOS
   `--windowed` produce un `.app`; se usa `--onedir` porque `--onefile` + `.app` es deprecado
   y arranca más lento. El nombre del bundle va **sin versión** (`GitMultiProfileSSH.app`)
   para que su ruta en `/Applications` sea estable entre actualizaciones; la versión va en
   el nombre del `.dmg`.
2. **Firma ad-hoc** (`-` = sin identidad) y verificación:
   ```python
   subprocess.run(["codesign", "--force", "--deep", "--sign", "-", app], check=True)
   subprocess.run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", app], check=True)
   ```
   Si la verificación falla, el build falla antes de empaquetar (por eso el release no sale roto).
3. **Carpeta de staging** con el `.app` y un symlink a `/Applications`, para que al montar el
   volumen se vea el clásico "arrastra a Aplicaciones":
   ```python
   shutil.copytree(app, staging / app.name)
   os.symlink("/Applications", staging / "Applications")
   ```
4. **Crear el DMG con `hdiutil`** (viene con macOS, sin dependencias):
   ```
   hdiutil create -volname "Nombre del volumen" -srcfolder staging \
       -fs HFS+ -format UDZO -ov dist/App-<versión>-macos.dmg
   ```
   `UDZO` = comprimido. Alternativa más bonita (fondo, posición de iconos): `brew install
   create-dmg`, que es lo que usa matematicas-teacher.
5. **Limpiar `dist/`**: borrar `staging/`, el `.app` **y la carpeta onedir** que PyInstaller
   deja junto al `.app`. Debe quedar únicamente el `.dmg`.

## Workflow de GitHub Actions

- Job `build` con matriz `[ubuntu-22.04, windows-latest, macos-latest]`; cada uno corre
  `python build.py` y sube `dist/*` como artifact (`if-no-files-found: error`).
- Job `release` (solo si `refs/tags/v*`): descarga los artifacts, los aplana en `release/` y
  publica con `softprops/action-gh-release`.
- La versión sale del tag (`v1.2.1` → `1.2.1`); `build.py` la lee del tag exacto de `HEAD` (`_git_tag_version`) y la escribe en `VERSION`.

## Relación con el updater in-app

El bundle **sin versión** (`GitMultiProfileSSH.app`) no es solo estética: es lo que hace estable la
ruta en `/Applications` y permite que el updater reemplace la instalación en su sitio — monta el
DMG nuevo con `hdiutil attach -nobrowse -readonly`, copia con `ditto` a `<bundle>.new`, hace
detach y renombra el directorio (con restauración si algo falla; ver `git_complete_automator.py`,
`_install_update_macos`). La firma ad-hoc del build se conserva porque el swap solo cambia
archivos, no la identidad del bundle.

## Trampa que nos costó 3 tags (v1.2.1–v1.2.3 originales)

Con `--onedir --windowed`, PyInstaller deja en `dist/` **dos** cosas: `App.app` y la carpeta
`App/` con los mismos archivos. Borrar solo el `.app` no basta: el `upload-artifact` sube
`dist/*` recursivo, el release recibe cientos de archivos sueltos y alguno de **0 bytes**,
que GitHub rechaza (`size must be greater than or equal to 1`). El job `release` falla aunque
los tres builds hayan salido bien.

Arreglo: tras crear el DMG, borrar **todas** las carpetas de `dist/`:
```python
for d in dist_dir.iterdir():
    if d.is_dir():
        shutil.rmtree(d)
```
Chequeo rápido tras un release: `gh release view <tag> --json assets --jq '.assets[].name'`
debe listar solo `.dmg`, `.exe` y `.AppImage`.

## Si un release fallido deja tags y borradores

- Un tag fallido se borra con `git tag -d X && git push origin --delete X`.
- Un release en borrador con cientos de assets da `502/504` al borrarlo. Primero se borran
  los assets (`gh api -X DELETE repos/<owner>/<repo>/releases/assets/<id>`, en paralelo con
  `xargs -P 8`) y luego `gh release delete <tag> --yes`.
- Antes de reusar un número de tag, confirma que el borrador de ese tag ya no existe: la
  acción de release reutilizaría el borrador y arrastraría sus archivos viejos.

## Para otra app: qué cambiar

| Qué | Dónde |
|---|---|
| Nombre de app / volumen del DMG | `APP_NAME` y `-volname` |
| Icono `.icns` | `assets/icon.icns` (se genera con `iconutil` o Pillow) |
| Archivos de datos | `--add-data` (con `os.pathsep`) |
| App no-Python (Tauri/Electron) | mismo flujo: build → `codesign --sign -` → `hdiutil`/`create-dmg` → subir solo el `.dmg` |
| Firma real + notarización | certificado Developer ID + `codesign --options runtime` + `xcrun notarytool` (quita el aviso de Gatekeeper) |
