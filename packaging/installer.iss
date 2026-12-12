; Inno Setup script for Deeptorrent
; Build after PyInstaller: pyinstaller packaging/app.spec --clean
; Then open this script in Inno Setup and Compile.

#define MyAppName "DeepFlux"
#define MyAppVersion "10.0"
#define MyAppPublisher "DeepFlux"
#define MyAppExeName "DeepFlux.exe"
; PyInstaller onedir output, relative to this script (packaging/..\dist).
#ifndef BuildDir
#define BuildDir "..\dist"
#endif
#ifndef BuildOutputDir
#define BuildOutputDir BuildDir
#endif
; Bundled Jackett installer (fetched+hashed by packaging/fetch_jackett.py;
; the .exe is gitignored — builds without it simply skip the Jackett step).
#ifndef JackettDir
#define JackettDir "jackett"
#endif

[Setup]
AppId={{7E1A3C4D-8B2F-4C5E-9A1D-3F6E2B8C7A0D}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
OutputDir={#BuildOutputDir}
OutputBaseFilename=DeepFlux10.0Setup
SetupIconFile=icon.ico
Compression=lzma
SolidCompression=yes
; Pure black theme — DeepFlux4.png has a black background, so the
; wizard pages match it exactly and the logo blends in seamlessly.
WizardStyle=modern dark polar hidebevels
WizardBackColor=#000000
WizardImageFile=wizard_image.png
WizardSmallImageFile=wizard_small.png
WizardImageAlphaFormat=none
PrivilegesRequired=lowest
UninstallDisplayIcon={app}\{#MyAppExeName}
; Silent / minimal install: skip welcome, ready, and program-group pages.
; The user only picks the install directory (and optional desktop icon).
DisableWelcomePage=yes
DisableReadyPage=yes
DisableProgramGroupPage=yes
; /VERYSILENT or /SILENT from the command line skips even the directory page.
PrivilegesRequiredOverridesAllowed=dialog

; --- Code signing / SmartScreen -------------------------------------------
; Downloaded unsigned exes trigger "Windows protected your PC" (SmartScreen)
; and every release restarts from zero reputation. Nothing in this script
; can prevent that — only signing the SETUP EXE with a real certificate can.
; When a certificate exists, sign the inner launcher first:
;   signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 ^
;     dist\DeepFlux\DeepFlux.exe
; then build the installer with a registered sign tool, e.g.:
;   set DF_SIGNTOOL=deepflux
;   ISCC /Sdeepflux="C:\Program Files (x86)\Windows Kits\10\bin\10.0.26100.0\x64\signtool.exe" ^
;     sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 $f packaging\installer.iss
; Without DF_SIGNTOOL set, the build stays unsigned exactly as before.
#define DfSignTool GetEnv('DF_SIGNTOOL')
#if DfSignTool != ""
SignTool={#DfSignTool}
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Messages]
FinishedHeadingLabel=DeepFlux {#MyAppVersion} installation complete
; Keep this SHORT — the finished-page label has a fixed height (no scroll,
; no auto-grow), and long text gets cropped on machines with larger system
; fonts / text scaling. The full Chrome-extension steps live in the in-app
; Help → User Guide ("Chrome Extension" section).
FinishedLabel=DeepFlux has been installed successfully.%n%nThe Chrome native messaging host was registered automatically. For the Chrome extension steps, open Help → User Guide.%n%nIPTV playback bundles libmpv + FFmpeg (LGPL); license notices are in _internal\licenses\.

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

; UPGRADE HYGIENE (2026-11-10 incident): PyInstaller's _internal changes
; shape between builds, and Inno only replaces files it ships — anything
; the new bundle no longer carries LINGERS. 7.6.1's leftover
; _internal\backports\zstd\ (namespace dir with only the .pyd) made
; urllib3 2.8's `backports.zstd.ZstdError` lookup crash EVERY later build
; at boot ("Failed to execute script 'main'"). Wipe _internal before the
; fresh bundle lands; nothing runtime-writable lives in there (per-user
; data is in ~/.deeptorrent; the extracted flaresolverr/ tree sits NEXT TO
; the app; jackett/ and flaresolverr/ PINNED.json are re-shipped below).
[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#BuildDir}\DeepFlux\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs overwritereadonly
; Jackett final step payload: the official installer (GPL-2.0, unmodified)
; that --setup-jackett runs elevated, plus its license notice.
Source: "{#JackettDir}\Jackett.Installer.Windows.exe"; DestDir: "{app}\_internal\jackett"; Flags: ignoreversion skipifsourcedoesntexist
Source: "{#JackettDir}\jackett-gpl2.txt"; DestDir: "{app}\_internal\licenses"; Flags: ignoreversion skipifsourcedoesntexist
; FlareSolverr final step: NOT bundled as a zip since 6.0 — the 378 MB zip
; pushed the setup exe past Vercel's per-file serving cap (751.3 MB served
; fine as 5.9; 802.4 MB hard-500s). --setup-flaresolverr downloads the
; pinned official release (digest-checked, PINNED.json ships in the app)
; and links it into Jackett. Only the MIT notice ships here.
#ifndef FlareSolverrDir
#define FlareSolverrDir "flaresolverr"
#endif
Source: "{#FlareSolverrDir}\flaresolverr-mit.txt"; DestDir: "{app}\_internal\licenses"; Flags: ignoreversion skipifsourcedoesntexist
; Local AI step payload: the official llama.cpp CPU + Vulkan runtimes (MIT,
; unmodified) pinned by packaging/fetch_llama.py. They reach the app via
; app.spec's datas into _internal\llama (shipped by the recursive
; {#BuildDir} entry above — do NOT also add packaging\llama here: that
; duplicated every zip into the 6.0 setup, +52 MB of dead weight).
; --setup-localmodel extracts both into the user's data dir and downloads
; the hardware-matched uncensored GGUF (2-9 GB, from Hugging Face — never
; bundled here). Adds ~52 MB to the setup file.
Source: "llama\llama-mit.txt"; DestDir: "{app}\_internal\licenses"; Flags: ignoreversion skipifsourcedoesntexist

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{group}\IPTV Player Licenses (LGPL)"; Filename: "notepad.exe"; Parameters: "{app}\_internal\licenses\mpv-ffmpeg-lgpl.txt"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--register-associations"; Description: "Register file associations (.torrent, magnet:, media, html)"; Flags: runhidden
; Jackett final step — MUST stay BEFORE the launch entry so the app only
; starts once the service is linked. Runs the bundled installer elevated
; (one UAC), reads Jackett's API key, adds its public indexers and tests
; the connection. No nowait: the entries are sequential.
Filename: "{app}\{#MyAppExeName}"; Parameters: "--setup-jackett"; Description: "Set up Jackett torrent search now (recommended) — installs the service and public sources"; Flags: postinstall skipifsilent
; FlareSolverr final step — after Jackett (it pushes the URL into Jackett's
; config) and before launch. Downloads the pinned official release (~378 MB,
; digest-checked), extracts it (~700 MB on disk), starts the local service
; and links it, unlocking Cloudflare-protected indexers. Measured 2026-10-13:
; 15 of 19 walled indexers functional.
Filename: "{app}\{#MyAppExeName}"; Parameters: "--setup-flaresolverr"; Description: "Install FlareSolverr to unblock Cloudflare-protected torrent sites (downloads about 700 MB)"; Flags: postinstall skipifsilent
; Local AI final step — after FlareSolverr, before launch. Extracts the
; bundled llama.cpp runtimes and downloads the uncensored model matched to
; this PC (2-9 GB from Hugging Face, resumable), then makes it the default
; agent. OPT-IN since 2026-10-21 (owner decision): the shipped DeepSeek key
; is the out-of-the-box default agent; users switch to local models later
; from File -> API Keys -> AI if they wish. Skips cleanly on machines too
; small for any local model.
Filename: "{app}\{#MyAppExeName}"; Parameters: "--setup-localmodel"; Description: "Optional: set up local uncensored AI on this PC (2-9 GB download, no account — you can also do this later from the AI settings)"; Flags: postinstall skipifsilent
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--unregister-native-host"; RunOnceId: "UnregisterNativeHost"
Filename: "{app}\{#MyAppExeName}"; Parameters: "--unregister-associations"; RunOnceId: "UnregisterAssociations"

[UninstallDelete]
; Delete everything in the install directory (including files not tracked by the installer)
Type: filesandordirs; Name: "{app}\*"
Type: dirifempty; Name: "{app}"

[Code]
procedure CurPageChanged(CurPageID: Integer);
var
  I: Integer;
begin
  // Default-CHECK the final-step checkboxes: Inno always creates
  // postinstall checkboxes unchecked, and the whole point of the steps is
  // that a default install ships a working torrent search (user decision
  // 2026-09-16; extended to FlareSolverr 2026-10-13). Local AI is NOT
  // default-checked (owner decision 2026-10-21 — the shipped DeepSeek key
  // is the default agent; local models are an opt-in later choice). Runs
  // when the finished page is built, after the RunList is populated.
  if CurPageID <> wpFinished then
    Exit;
  for I := 0 to WizardForm.RunList.Items.Count - 1 do
    if (Pos('Jackett', WizardForm.RunList.ItemCaption[I]) > 0) or
       (Pos('FlareSolverr', WizardForm.RunList.ItemCaption[I]) > 0) then
      WizardForm.RunList.Checked[I] := True;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ConfigPath: String;
  Config: String;
begin
  if CurStep <> ssPostInstall then
    Exit;

  // The app reads its config from ~/.deeptorrent/config.json
  // (DeeptorrentConfig.default_config_path) — NOT AppData\Roaming.
  ConfigPath := GetEnv('USERPROFILE') + '\.deeptorrent\config.json';
  ForceDirectories(ExtractFilePath(ConfigPath));

  // PRESERVE the user's config across installs and updates (owner decision
  // 2026-09-19): the seed below only lands on FRESH installs (no config
  // yet). Deleting an existing config here would silently wipe every
  // source, API key and setting on each upgrade — the in-app auto-updater
  // (infra/updater.py) relies on upgrades keeping the file. Key-rotation
  // safety: config.from_file re-injects the CURRENT shared key on every
  // load (and scrubs any saved copy of it), so a preserved config can never
  // pin a rotated-out key over the new one.
  if FileExists(ConfigPath) then
    Exit;

  // The seed is MINIMAL on purpose: config.py is the single source of
  // truth for every setting (from_file fills in all defaults), and the
  // only shipped value is the sample IPTV playlist below. History
  // (found 2026-09-16): this seed used to duplicate the whole default
  // config WITH trailing commas — invalid JSON, which from_file silently
  // discarded, so fresh installs always ran on config.py defaults anyway
  // while the stale copy fossilized (youtube homepage, adblock off, …).
  // Do NOT paste defaults back in here; ship only real overrides.
  // The sample source: iptv-org Macau country playlist — 7 free-to-air
  // channels, no credentials, verified to serve #EXTM3U — so the Play tab
  // has content on first launch (user decision 2026-09-16). Users add
  // their own in Play → Sources and can remove this one there. A fixed id
  // (not a uuid) keeps re-installs idempotent.
  Config := '{' + #13#10 +
    '  "iptv": {' + #13#10 +
    '    "sources": [' + #13#10 +
    '      {"id": "macau-iptv-org", "name": "Macau", "kind": "m3u_url", ' +
    '"url": "https://iptv-org.github.io/iptv/countries/mo.m3u", "enabled": true}' + #13#10 +
    '    ]' + #13#10 +
    '  }' + #13#10 +
    '}';

  SaveStringToFile(ConfigPath, Config, False);
end;

function InitializeUninstall(): Boolean;
begin
  // The uninstaller wipes the WHOLE ~/.deeptorrent data dir (config.json,
  // API keys, install_id, fast-resume, indexer health, extracted llama
  // runtimes, multi-GB downloaded GGUFs) with no other warning — ask first
  // (review 2026-11-06; CurUninstallStepChanged usPostUninstall below).
  Result := MsgBox(
    'Uninstalling DeepFlux will also DELETE all user data: settings, API ' +
    'keys, download history, local AI models and caches.' + #13#10 + #13#10 +
    'Continue?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  AppDataDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    // Clean up user AppData: config.json, native messaging host manifest, etc.
    AppDataDir := ExpandConstant('{userappdata}\DeepTorrent');
    if DirExists(AppDataDir) then
      DelTree(AppDataDir, True, True, True);

    // Also clean up the Deeptorrent (lowercase) config directory.
    AppDataDir := ExpandConstant('{userappdata}\Deeptorrent');
    if DirExists(AppDataDir) then
      DelTree(AppDataDir, True, True, True);

    // And the real data dir: ~/.deeptorrent (config, logs, caches, resume data,
    // browser profile).
    AppDataDir := GetEnv('USERPROFILE') + '\.deeptorrent';
    if DirExists(AppDataDir) then
      DelTree(AppDataDir, True, True, True);
  end;
end;
