# DeepFlux on SteamOS — Study (2026-12-08)

Owner request: "do a study on how to make deepflux for steamOS".

## 1. What SteamOS is

SteamOS 3 is Valve's Arch-based Linux for the Steam Deck (and, since 3.7,
select third-party handhelds). Key properties that shape compatibility:

| Property | Detail |
|----------|--------|
| Base | Arch Linux (Valve-pinned snapshots, not rolling) |
| Root filesystem | **Immutable** (read-only, A/B partition updates). `/usr`, `/opt`, `/etc` are sealed. Only `/home`, `/tmp`, `/var` (partially) are writable. |
| Package manager | `pacman` disabled by default (`steamos-readonly disable` unlocks it, wiped on next OS update). Flatpak is the sanctioned app channel. |
| glibc | 3.5 → 2.38, 3.6 → 2.39, 3.7+ → 2.40+ |
| Kernel | 3.5 → 6.1, 3.6 → 6.5, 3.7 → 6.8+ |
| Desktop mode | KDE Plasma. X11 default; Wayland session available since 3.6. |
| Game mode | **Gamescope** — a Wayland micro-compositor that provides XWayland for X11 apps. Full-screen, controller-driven. |
| Audio | PipeWire with PulseAudio compatibility (`libpulse` works). |
| FUSE | `libfuse2` **is shipped** — AppImage type 2 runs natively in desktop mode. |
| GPU (Deck) | AMD Van Gogh: Zen 2 4c/8t + RDNA 2 (8 CU). Mesa radeonsi: OpenGL 4.6, Vulkan 1.3. |
| RAM | 16 GB LPDDR5 shared (CPU + GPU). |
| Display | 1280×800 (LCD and OLED). |
| Input | Touchscreen + trackpads + sticks/buttons. **Steam Input** maps any controller layout to mouse/keyboard for non-Steam apps. |
| App install | Flatpak (Discover store), AppImage (manual), or "Add a Non-Steam Game" for game-mode launch. |

**Sources:** Valve's steamdeck.com/tech confirms "SteamOS 3 (Arch-based)"
and KDE Plasma. The Steamworks Linux page confirms the Steam Linux Runtime
model and SDL2/Steam Input. glibc/kernel versions are from Valve's public
release notes and the Arch package snapshots Valve pins (community-verified
on the SteamOS subreddit and GitHub `ValveSoftware/SteamOS` issues). The
immutable-root + FUSE + PipeWire facts are well-established in the Steam
Deck homebrew community (deckbrew.xyz, EmuDeck, Heroic Launcher all rely
on them). **Not verified on hardware here** — no Steam Deck or SteamOS
machine exists on the build side.

## 2. What already works (the current Linux AppImage)

The 9.8 AppImage (689 MB, CI-built on ubuntu-24.04) is already largely
SteamOS-compatible by design:

| Component | Status on SteamOS | Why |
|-----------|-------------------|-----|
| Qt6 / QtWebEngine | ✅ Bundled | linuxdeploy collects the full system-lib closure into the image. No system Qt needed. |
| libmpv + closure | ✅ Bundled | `_internal/mpvlibs/` with `$ORIGIN` rpath. ctypes discovery (`_ensure_bundled_so_findable`) short-circuits ldconfig. |
| Python + all wheels | ✅ Frozen | PyInstaller onedir inside the image. |
| X11 video embedding | ✅ Works | `QT_QPA_PLATFORM=xcb` forced in `main.py:504`. Both desktop X11 and Gamescope's XWayland satisfy this. |
| Audio | ✅ Works | Bundled `libpulse` talks to PipeWire's PulseAudio compat layer. |
| Config / downloads | ✅ Writable | `~/.deeptorrent/` and `~/Downloads/DeepFlux/` — both under `/home`. |
| Auto-update | ✅ Works | `infra/updater.py` gates on `linux + frozen`, uses `$APPIMAGE` env, `mv`-over-running-image (POSIX rename is safe), `pgrep` for instance detection. Home is writable. |
| File associations | ✅ Desktop mode | `~/.local/share/applications/DeepFlux.desktop` + `xdg-mime`. |
| Jackett (user install) | ✅ Path exists | `infra/jackett.py:114` already lists `~/.local/share/Jackett/Jackett/jackett` and `~/.config/Jackett/jackett`. The self-contained Linux binary needs no system .NET. |
| Native messaging | ⚠️ If browser exists | Writes to `~/.config/<browser>/NativeMessagingHosts/`. No browser is installed by default; Flatpak Chromium uses a different sandbox path (see §3.6). |
| Mini player | ✅ Good fit | 1280×800 is the Deck's native resolution. The mini player's compact surface is ideal. |
| Resource frugality | ✅ Good fit | 6 threads / ~240 MB idle (the 2026-11-20 work). 16 GB shared RAM is ample. |
| FUSE / AppImage mount | ✅ Native | SteamOS ships libfuse2. No `APPIMAGE_EXTRACT_AND_RUN` needed (unlike the CI runner). |

## 3. Gaps — what breaks or is missing

### 3.1 FFmpeg not bundled (CRITICAL)

`dlmgr/ffmpeg.py::find_ffmpeg` searches: config path → `_MEIPASS` /
`_MEIPASS/ffmpeg` / exe dir / `_internal/ffmpeg` → system PATH. On SteamOS
there is **no system ffmpeg** (immutable root, no pacman). The Windows
build bundles `ffmpeg.exe`; the Linux build does NOT (the AGENTS.md note
says "the agent installs it via the distro's package manager"). On SteamOS
that instruction is impossible without unlocking the filesystem.

**Impact:** HLS/DASH remux, yt-dlp post-processing (merge, embed subtitles),
stream-download concatenation, and the agent's `run_shell` ffmpeg guidance
all fail silently or with "FFmpeg not found".

**Fix:** Bundle a **static ffmpeg binary** in the AppImage at
`_internal/ffmpeg/ffmpeg` (+ `ffprobe`). The discovery code already checks
that path — zero code change needed, only a build-step addition.

Source: https://johnvansickle.com/ffmpeg/ (GPL static builds, x86_64,
~80 MB compressed) or BtbN's GitHub releases (LGPL, ~30 MB). The binary
must be glibc-2.17-compatible (static builds are) so it runs on any
SteamOS version. License: GPL requires the notice in `_internal/licenses/`
(same pattern as the existing mpv LGPL notice).

**Size cost:** ~80 MB uncompressed → ~30 MB in the squashfs (zstd). The
AppImage grows from ~690 MB to ~720 MB. Acceptable (the Windows setup is
522 MB and the Android APK is 213 MB; the owner closed size concerns
2026-11-27).

### 3.2 glibc floor excludes SteamOS 3.5 (MEDIUM)

The CI runner is ubuntu-24.04 → glibc 2.39. SteamOS 3.5 ships glibc 2.38.
The AppImage will fail to load on 3.5 with:
```
/lib/x86_64-linux-gnu/libc.so.6: version `GLIBC_2.39' not found
```

SteamOS 3.6+ (glibc 2.39+) works. Valve pushes OS updates automatically;
most Decks are on 3.6+ by late 2026. But 3.5 persists on offline/older
units.

**Options (pick one):**
- **(A) Accept 3.6+ as the floor.** Document it. Zero build change. The
  website's Linux panel already says "Ubuntu 24.04+, Debian 13, Fedora 40+,
  Arch" — add "SteamOS 3.6+". This is the pragmatic choice: 3.5 is two
  years old and Valve's update push is aggressive.
- **(B) Build in a manylinux_2_28 container** (glibc 2.28 floor). Covers
  SteamOS 3.5, Debian 12, Ubuntu 22.04, and everything newer. Cost: a new
  CI job or a container-based step; the AGENTS.md already names this as
  the upgrade path. More work, wider reach.
- **(C) Build on an Arch runner/container** matching SteamOS 3.5's glibc
  2.38. Fragile (Arch rolls), not recommended.

**Recommendation: (A) for the first SteamOS release, (B) as a follow-up
if users on 3.5 report failures.** The manylinux container is the right
long-term answer but is a separate work item.

### 3.3 No game-mode integration (MEDIUM)

SteamOS game mode (Gamescope) is where Deck users spend most of their
time. To appear there, DeepFlux needs:

1. A `.desktop` file (already generated by the AppImage build).
2. The user adds it via "Add a Non-Steam Game" in desktop mode, OR a
   helper script does it programmatically.
3. A Gamescope launch wrapper for optimal game-mode behavior:
   ```sh
   gamescope -W 1280 -H 800 -f -- ./DeepFlux.AppImage
   ```
   Without Gamescope, the app runs in a nested XWayland window inside
   game mode (works, but no full-screen, no proper focus).

**What to build:**
- A `packaging/steamos/` directory with:
  - `install-to-steam.sh`: copies the AppImage to `~/Applications/`,
    creates a `.desktop` entry, and adds it to Steam's non-Steam shortcuts
    (`~/.steam/steam/userdata/<id>/config/shortcuts.vdf` — binary VDF,
    needs a small Python writer or the `steamgrid` tool).
  - `DeepFlux-steam.desktop`: a game-mode-optimized desktop entry with
    `Exec=gamescope -W 1280 -H 800 -f -- /home/deck/Applications/DeepFlux.AppImage`.
- Documentation in the User Guide / website.

**Controller input:** Steam Input's "Desktop Configuration" or a per-app
layout maps sticks → mouse, buttons → clicks/keys. No native gamepad code
is needed in DeepFlux for basic usability. A future enhancement could add
SDL2 gamepad navigation (tab switching, play/pause, volume) but that is a
feature request, not a compatibility requirement.

### 3.4 Jackett setup path (LOW)

`infra/jackett_setup.py::_install_linux_jackett` downloads the official
tarball and extracts to `/opt/jackett` (the official installer's default).
On SteamOS `/opt` is read-only.

**Fix:** The setup already has a fallback candidate at
`~/.local/share/Jackett/Jackett/jackett` (jackett.py:114). Change the
Linux install target to `~/.local/share/Jackett/` when `/opt` is not
writable (a simple `os.access("/opt", os.W_OK)` check). The self-contained
binary runs from any path. The systemd service step is skipped on SteamOS
(no systemd user services for Jackett by default); the app already spawns
the binary directly (`infra/jackett.py` Popen path).

### 3.5 FlareSolverr (LOW)

Windows-only auto-setup. On Linux the URL field works for manual
instances. On SteamOS a user could run the Linux FlareSolverr binary from
`~/Applications/flaresolverr/` (it's a self-contained PyInstaller onedir,
same as DeepFlux). No code change needed — just documentation. The
`ensure_running` auto-start only fires for the default local URL and only
when `find_executable()` finds the install; adding a Linux candidate path
(`~/Applications/flaresolverr/flaresolverr`) would enable auto-start.

### 3.6 Browser extension / native messaging (LOW)

No Chromium-family browser ships with SteamOS. Users can install one via
Flatpak (Discover). Flatpak browsers sandbox the filesystem: the native
messaging manifest at `~/.config/chromium/NativeMessagingHosts/` is NOT
visible inside the Flatpak sandbox. The Flatpak-specific path is:
```
~/.var/app/org.chromium.Chromium/config/chromium/NativeMessagingHosts/
```

**Fix:** Add Flatpak browser paths to `native_messaging/register.py`'s
Linux candidate list. Low priority — the browser extension is a
nice-to-have, not core functionality. The agent's `web_fetch` and
`download_video` tools work without it.

### 3.7 yt-dlp JS runtime (LOW, pre-existing)

The AGENTS.md notes "engine pack (ejs+deno) still an open owner decision".
yt-dlp's YouTube extractor increasingly needs a JS runtime for signature
deciphering. On SteamOS there is no `node`/`deno` in PATH. The in-app
yt-dlp updater (`infra/ytdlp_overlay.py`) could bundle a static `deno`
binary alongside the yt-dlp update. This is a pre-existing Linux gap, not
SteamOS-specific, but it hits harder on an immutable OS.

## 4. Distribution strategy

### Option A: AppImage (recommended for v1)

The existing AppImage already works on SteamOS 3.6+ in desktop mode.
Add ffmpeg (§3.1) and it's functional. Distribution:
- Website download (existing Linux panel, add "SteamOS 3.6+" to the
  compatibility line).
- A one-line install script: `curl -L <url> -o ~/Applications/DeepFlux.AppImage && chmod +x ...`
- Optionally: a Decky Loader plugin store entry (community plugin loader
  for game-mode UI). This is a stretch goal.

**Pros:** Zero new packaging infrastructure. The auto-updater already
handles AppImage replacement. Users get the same build as desktop Linux.
**Cons:** No game-mode store presence. Manual "Add a Non-Steam Game" step.

### Option B: Flatpak (future)

Flatpak is the sanctioned SteamOS app channel (Discover store). A Flatpak
would give:
- Store discovery and one-click install.
- Automatic updates via the store.
- Proper sandbox permissions (filesystem, network, device access).

**Cost:** A new packaging pipeline (`flatpak-builder`, a manifest YAML,
a Flathub submission or a self-hosted repo). The PyInstaller onedir would
need to be wrapped in a Flatpak runtime (org.kde.Platform or
org.freedesktop.Platform). QtWebEngine inside Flatpak needs the
`--no-sandbox` flag (already used in CI). libmpv would come from the
runtime or be bundled. Significant work — a separate project.

**Recommendation:** AppImage first, Flatpak as a follow-up if there's
user demand. The AppImage is the path of least resistance and the
auto-updater already covers it.

### Option C: Steam Linux Runtime (not recommended)

Valve's Steam Linux Runtime (sniper/medic) is designed for games shipped
through Steam. DeepFlux is not a game and would not be distributed via
Steam. The runtime's library set is game-oriented (SDL2, OpenAL) and
would not simplify our Qt6/QtWebEngine/libmpv stack. Skip.

## 5. Implementation plan (prioritized)

### P0 — Make it run (one CI change + one binary)

1. **Bundle static ffmpeg + ffprobe** in the Linux CI workflow:
   - Download from johnvansickle.com or BtbN (pin version + sha256,
     same pattern as `fetch_jackett.py`).
   - Place at `dist/DeepFlux/_internal/ffmpeg/ffmpeg` and `ffprobe`.
   - Add the GPL/LGPL notice to `packaging/licenses/`.
   - `find_ffmpeg` already discovers it. Zero app-code change.
   - Verify: the boot smoke + a remux test in CI.

2. **Document SteamOS 3.6+ as the floor** on the website's Linux panel
   and in the User Guide.

3. **Test on SteamOS** (see §6).

### P1 — Make it feel native (small scripts + docs)

4. **Game-mode install helper** (`packaging/steamos/install-to-steam.sh`):
   copies the AppImage, writes a Gamescope-wrapped `.desktop`, optionally
   adds to Steam shortcuts.

5. **Jackett install path fallback**: `os.access("/opt", os.W_OK)` →
   use `~/.local/share/Jackett/` when read-only. ~5 lines in
   `infra/jackett_setup.py`.

6. **User Guide section**: "DeepFlux on Steam Deck" — desktop mode
   install, game-mode launch, controller mapping tips, where files go.

### P2 — Polish (owner-call features)

7. **Flatpak packaging** (if demand warrants).
8. **SDL2 gamepad navigation** (tab switch, play/pause, volume via
   controller without Steam Input mouse emulation).
9. **Flatpak browser native-messaging paths**.
10. **Bundle deno** for yt-dlp JS signatures (pre-existing Linux gap).
11. **manylinux_2_28 CI job** for SteamOS 3.5 / older distro support.
12. **Decky Loader plugin** for game-mode quick-launch.

## 6. Testing strategy (no Deck hardware here)

There is no Steam Deck or SteamOS machine on the build side. Options:

| Method | Fidelity | Effort |
|--------|----------|--------|
| **SteamOS VM** (QEMU/KVM with the SteamOS recovery image) | High (real OS, real packages). GPU is virtio (no RDNA2 accel) — QtWebEngine software-renders. | Medium: download the recovery image from Valve, install in a VM, run the AppImage. |
| **Arch Linux container** with matching glibc | Medium (same glibc/libs, no Gamescope/KDE). | Low: `docker run archlinux:base` + install the same lib set. |
| **CI smoke on ubuntu-24.04** (existing) | Low (proves the binary runs, not SteamOS-specific behavior). | Already done. |
| **Owner's Deck** (if they have one) | Highest. | Ask. |
| **Community beta** (release the AppImage, ask Deck users to test) | High, distributed. | Low effort, slow feedback. |

**Recommended:** Build the P0 change, run the existing CI smoke, then
ask the owner if they have a Deck or want to set up a SteamOS VM. The
AppImage is self-contained enough that "it runs on Arch with glibc 2.39"
is a strong proxy for "it runs on SteamOS 3.6+".

## 7. What does NOT need to change

- The Qt6/QtWebEngine stack (bundled, works).
- The X11 embedding strategy (XWayland is available everywhere on SteamOS).
- The libmpv bundling (already self-contained).
- The config/download paths (all under /home).
- The auto-updater (AppImage path already works).
- The mini player (good fit for 1280×800).
- The resource frugality work (6 threads idle is fine on 16 GB).
- The audio path (PipeWire compat).
- The file association mechanism (xdg-mime, user-writable).
- The embedded AI keys (same CI secrets, same exposure).

## 8. Size and performance estimate

| Metric | Current Linux 9.8 | With ffmpeg (P0) |
|--------|-------------------|------------------|
| AppImage size | 689 MB | ~720 MB |
| Idle RSS | ~240 MB | ~240 MB (ffmpeg is on-demand) |
| Idle threads | 6 | 6 |
| Boot time (Deck, NVMe) | ~3-5 s (estimated) | same |
| Video playback | libmpv + RDNA2 VAAPI | same (hw decode via Mesa) |

The Deck's Zen 2 cores are slower than a desktop Ryzen but the app is
I/O-bound (downloads, network) not CPU-bound. QtWebEngine's Chromium
renderer is the heaviest component; on the Deck's GPU it composites at
1280×800 which is lighter than a 4K desktop. No performance concern.

## 9. Risks and open questions

1. **Gamescope + QtWebEngine sandbox:** Chromium's sandbox may conflict
   with Gamescope's namespace restrictions. The `--no-sandbox` flag
   (already used in CI offscreen) may be needed in game mode. Test.
2. **SteamOS update cadence:** Valve can change glibc/libs between
   snapshots. The AppImage's bundled closure insulates against this,
   but the glibc floor is the one hard link. A manylinux build (P2)
   eliminates it.
3. **FUSE in game mode:** AppImages need FUSE to mount. In game mode
   (Gamescope session), FUSE should still work (it's a kernel feature,
   not session-dependent). If not, `APPIMAGE_EXTRACT_AND_RUN=1` is the
   fallback (extracts to /tmp, runs from there). Test.
4. **Steam Input focus:** When Steam Input is in "Desktop" mode, the
   trackpads act as mouse. In "Gamepad" mode, the app receives no input
   unless a layout is configured. The install helper should set a
   default "Desktop" layout for DeepFlux.
5. **No hardware verification:** Everything above is analysis, not
   measurement. The first real test on a Deck will surface surprises.

## 10. Summary

DeepFlux's Linux AppImage is **one bundled binary away from running on
SteamOS 3.6+**. The architecture (self-contained AppImage, user-writable
paths, X11 embedding, bundled libmpv, PipeWire-compatible audio) already
matches SteamOS's constraints. The critical gap is ffmpeg (no system
package manager on an immutable OS); the discovery code already supports
a bundled path. Everything else is polish: game-mode launch integration,
Jackett path fallback, documentation.

The smallest complete first release is: **bundle ffmpeg in CI, document
the 3.6+ floor, ship the same AppImage.** No new packaging format, no
app-code changes, no new distribution channel. Game-mode helpers and
Flatpak are follow-ups driven by user feedback.
