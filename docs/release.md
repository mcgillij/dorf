# Desktop release and distribution

The Godot desktop pet is versioned from the repository root `VERSION` file
(currently `0.1.0`). `scripts/version.py sync` keeps `project.godot`
(`config/version`), the API contract, Python packages, and Android metadata in
step; `python3 scripts/version.py check` verifies them in CI and in
`bash scripts/verify.sh client-lint`.

The About dialog in the pet shows the Godot version, license, connected server
and a manual **Check for updates** action. Set `DORF_UPDATE_URL` to point at an
override JSON endpoint (`{"tag_name": "v0.1.0"}` or `{"version": "0.1.0"}`).
The default is the GitHub latest-release API. Failed or offline checks show an
error in the dialog and never block the pet; no telemetry or automatic
background requests are made.

## Export presets

`export_presets.cfg` defines three release presets:

| Preset | Platform | Default output | Notes |
|---|---|---|---|
| `Linux` | Linux x86_64 | `dist/dorf.x86_64` | Existing preset; `just export` uses it. |
| `Windows Desktop` | Windows x86_64 | `dist/dorf.exe` | Embedded PCK, DORF product/file metadata, `res://icon.svg`. |
| `macOS` | macOS universal | `dist/dorf.zip` | Bundle id `org.dorf.desktop`, `Utility` category, Intel + Apple Silicon. |

Export templates are not vendored in this repository. Install the matching
Godot 4.8 export templates in the editor (**Editor → Manage Export Templates**)
or via the release workflow before running a release export. Pack-only
validation works without templates:

```sh
godot --headless --path . --import
godot --headless --path . --export-pack "Linux" /tmp/dorf-linux.pck
godot --headless --path . --export-pack "Windows Desktop" /tmp/dorf-windows.pck
godot --headless --path . --export-pack "macOS" /tmp/dorf-macos.pck
```

With templates installed, build release artifacts headlessly:

```sh
godot --headless --path . --export-release "Linux" dist/dorf.x86_64
godot --headless --path . --export-release "Windows Desktop" dist/dorf.exe
godot --headless --path . --export-release "macOS" dist/dorf.zip
```

The existing tag workflow (`.github/workflows/release.yml`) publishes the Linux
pet export and Android APK. Windows/macOS jobs can run the same preset commands
on Windows/macOS runners when code signing and notarization credentials are
available; keep artifact names deterministic and publish SHA-256 checksums.

### Release artifact layout

Recommended staging layout for a tagged release:

```
dist/
  dorf-linux-<version>/
    dorf.x86_64
    dorf.desktop
    dorf.svg
    dorf-summon.sh
    LICENSE
    README.md
  dorf-windows-<version>/
    dorf.exe
    LICENSE
    README.md
  dorf-macos-<version>/
    dorf.zip
    LICENSE
    README.md
  dorf-android-<version>-debug.apk        # existing workflow artifact
```

Version tags must match `VERSION` (`v0.1.0` for the current release). The
release job validates `scripts/version.py check` and the script test suite
before building.

### Platform signing notes

- **Linux**: the exported binary is unsigned; publish a SHA-256 checksum.
  Users may `chmod +x dorf.x86_64`. Runtime needs a desktop session with X11 or
  Wayland; tray/status support depends on the desktop environment (see below).
- **Windows**: the preset leaves code signing disabled by default. For public
  releases configure `codesign/enable` and a certificate/`signtool` in the
  Windows export environment, or document the SmartScreen warning.
- **macOS**: the zip is unsigned by default (`codesign/codesign=0`). For public
  releases configure Developer ID signing and notarization in the macOS preset
  and export environment. Apple Silicon and Intel are included in the universal
  binary; the preset requests network client access when sandboxing is enabled.

## Linux launcher and icon

Tracked desktop integration files live in `packaging/linux/`:

- `dorf.desktop` — application launcher (`Exec=dorf`, `Icon=dorf`).
- `dorf.svg` — launcher icon (mirrors `icon.svg`).
- `dorf-summon.sh` — optional global-hotkey fallback helper.

Install from a checkout or staged release directory (replace `dorf` with the
path to the exported binary if it is not on `PATH`):

```sh
install -Dm755 dorf.x86_64 ~/.local/bin/dorf
install -Dm644 packaging/linux/dorf.svg ~/.local/share/icons/hicolor/scalable/apps/dorf.svg
install -Dm644 packaging/linux/dorf.desktop ~/.local/share/applications/dorf.desktop
install -Dm755 packaging/linux/dorf-summon.sh ~/.local/bin/dorf-summon
update-desktop-database ~/.local/share/applications 2>/dev/null || true
```

Some launchers also require the SVG in a sized directory or a `gtk-update-icon-cache`
refresh. `Terminal=false` and `StartupNotify=false` keep the pet out of the
dock/taskbar on desktops that honor the entry.

## Tray, taskbar, and global hotkey support

- **Status/tray icon**: Godot 4.8 provides `StatusIndicator`. The pet uses it
  when `DisplayServer.has_feature(DisplayServer.FEATURE_STATUS_INDICATOR)` is
  true (implemented by Godot on macOS and Windows). Left click toggles the
  prompt window; right click opens the pet menu. Headless and unsupported
  display servers skip creation without errors. On Linux, if the optional
  `yad` tool is installed, the pet starts a `yad --notification` tray icon
  whose click writes the summon file; otherwise bind the launcher or
  `dorf-summon.sh` in your desktop environment.
- **Global hotkey**: Godot 4.8 has no native global shortcut API. Use the
  optional summon-file fallback: bind your desktop environment's shortcut to
  `dorf-summon.sh` (or set `DORF_SUMMON_FILE` consistently in the pet's
  environment). The pet polls that file every 0.5s and toggles/focuses the
  prompt. Examples:

  ```sh
  # GNOME: custom shortcut command
  /home/you/.local/bin/dorf-summon

  # KDE: System Settings -> Shortcuts -> Custom -> Command/URL
  #   Trigger: Ctrl+Alt+D   Action: /home/you/.local/bin/dorf-summon

  # sxhkd / xbindkeys
  ctrl + alt + d
      /home/you/.local/bin/dorf-summon
  ```

  Wayland restrictions may block some desktop hotkey tools; the summon file
  still works whenever the shortcut command can execute.
- **Hide from taskbar**: toggled from the pet context menu (on by default) and
  persisted in `user://dorf_window.cfg`. It uses Godot's `popup_wm_hint`
  window flag, which omits the window from the taskbar/window list on X11,
  Windows and macOS where the window manager honors it. Some Wayland
  compositors ignore the hint; use your compositor's window rules if needed.

## Desktop notifications

Desktop notifications are opt-in in **Settings → Desktop notification when a
reply arrives while hidden** (persisted in `user://dorf_settings.cfg`). The pet
still shows the on-pet badge and optional auto-open. Commands are built as
argument arrays without a shell so reply text cannot inject commands, with a
bounded body (~190 characters):

- Linux/BSD: `timeout 5s notify-send --app-name=DORF --urgency=normal <title> <body>`
  (requires `libnotify-bin`/`notify-send`).
- macOS: `osascript -e 'display notification ... with title ...'` with
  AppleScript escaping.
- Windows: `powershell -NoProfile -NonInteractive -Command ...` using a
  disposable `NotifyIcon` balloon tip.

Headless runs and missing helper executables skip notification delivery
silently. The context menu, About dialog, Markdown rendering, and pet visuals
are documented in the root [README](../README.md#run-the-desktop-pet).
