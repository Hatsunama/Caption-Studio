# Caption Studio

Caption Studio is a local-first subtitle and video editor for Android. Import footage, generate word-timed captions on your phone, and edit your video without transcription credits, required watermarks, or an API key.

## Download and install

Get the Android APK from [Caption Studio releases](https://github.com/Hatsunama/Caption-Studio/releases). Open **caption-studio-android.apk** on your phone, allow installation from your browser or file manager if Android asks, and follow the installer.

The release also includes **caption-studio-play-android.aab** for Google Play submission. An AAB is not directly installable on a phone.

- **Android:** 7.0 or newer.
- **Core editor and captions:** arm64-v8a, armeabi-v7a, x86, and x86_64.
- **Local translation:** Android 8.0 or newer, a supported 64-bit ABI (arm64-v8a or x86_64), and at least 4 GB of RAM.

The Android application ID is `com.xmilo_at_your_side.caption_studio`. APK and Google Play builds use separate signing identities. If Android reports a signing conflict, keep the error output and your existing installation: uninstalling or clearing app data deletes local projects and downloaded models. Older `com.hatsunama.captionstudio` packages retain separate storage; their projects are not migrated automatically.

### Install from a Windows PC

Install Google's [Android SDK Platform Tools](https://developer.android.com/tools/releases/platform-tools), Android SDK Build Tools, and Java. Add `adb` to `PATH`; keep Build Tools in the same SDK or add `apksigner` and `aapt2` (or `aapt`) to `PATH`.

Enable **USB debugging** in the phone's Developer options, connect and unlock it, and accept the debugging authorization prompt. Disconnect other phones and emulators: the installer requires exactly one authorized, online, fully booted device.

Paste this entire block into Windows PowerShell 5.1 or PowerShell 7:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $PSNativeCommandUseErrorActionPreference = $false
    $PowerShellExe = if ($PSVersionTable.PSEdition -eq 'Core') {
        Join-Path $PSHOME 'pwsh.exe'
    } else {
        Join-Path $PSHOME 'powershell.exe'
    }
    $Installer = Join-Path $env:TEMP ("install-caption-studio-" + [Guid]::NewGuid().ToString('N') + '.ps1')

    try {
        Invoke-WebRequest -UseBasicParsing `
            -Uri 'https://raw.githubusercontent.com/Hatsunama/Caption-Studio/main/scripts/install-caption-studio.ps1' `
            -OutFile $Installer
        & $PowerShellExe -NoProfile -ExecutionPolicy Bypass -File $Installer
        if ($LASTEXITCODE -ne 0) {
            throw "Caption Studio installer failed (exit $LASTEXITCODE). Keep the error output; do not uninstall or clear app data."
        }
    }
    finally {
        if (Test-Path -LiteralPath $Installer) {
            try {
                Remove-Item -LiteralPath $Installer -Force -ErrorAction Stop
                Write-Host 'Temporary installer script removed.'
            }
            catch {
                Write-Warning "Could not remove temporary installer ${Installer}: $($_.Exception.Message)"
            }
        }
    }
}
```

The maintained installer selects the highest eligible published version, including prereleases. It checks the APK's SHA-256, signature, pinned certificate, package, and release version before updating with `adb install -r`. It never uninstalls the app, clears its data, or allows a downgrade. It removes its own temporary downloads where possible and reports any cleanup failure.

<details>
<summary>Install with Termux</summary>

This downloads the release APK; it does not compile the app.

```bash
pkg update
pkg install curl jq
termux-setup-storage
apk_url=$(curl -fsSL 'https://api.github.com/repos/Hatsunama/Caption-Studio/releases?per_page=100' | jq -r '[.[] | select(.draft == false) | select(.tag_name | test("^v[0-9]+\\.[0-9]+\\.[0-9]+$")) | select(.assets | any(.name == "caption-studio-android.apk"))] | sort_by(.tag_name[1:] | split(".") | map(tonumber)) | last | .assets[] | select(.name == "caption-studio-android.apk") | .browser_download_url')
test -n "$apk_url" && test "$apk_url" != null || exit 1
curl -fL -o ~/storage/downloads/caption-studio-android.apk "$apk_url"
termux-open ~/storage/downloads/caption-studio-android.apk
```

Allow storage access when prompted. If Android shows an app chooser, select its package installer and allow installation from Termux.

</details>

## What you can do

- Generate and edit word-timed captions, style individual subtitles or the whole track, and add optional on-device translations.
- Choose bundled or imported fonts, colors, and caption animations.
- Add screen text, images, stickers, and optional watermarks.
- Drag, trim, split, reorder, and transform timeline items; adjust video framing, speed, volume, and transitions.
- Import or extract audio, record voice-over takes, and edit audio clips independently.
- Save local drafts, undo and redo edits, and relink original footage when file access changes.
- Export H.264/AAC video, SRT subtitles, and styled ASS subtitles without rewriting source media.

## Local AI and privacy

Caption generation downloads the approximately 32 MB Whisper caption model and a small speech-detection model once. Optional translation downloads an approximately 1.6 GB Qwen model. Downloads come from Hugging Face; network charges may apply. Turn off battery saver and keep Caption Studio open on the download screen until it finishes.

After setup, captions and translation run locally while the verified models remain installed. Normal transcription and translation do not upload your video, audio, or caption text. Machine-generated captions and translations should be reviewed before publishing.

Read the [privacy policy](PRIVACY.md), [model notices](MODEL_NOTICES.md), and [third-party notices](THIRD_PARTY_NOTICES.md). The app also includes offline privacy and license information.

## Build and contribute

Caption Studio uses Expo SDK 57, React Native 0.86, Expo SQLite, `expo-video`, `whisper.rn`, and custom Android modules for media processing and LiteRT-LM translation. It requires a native Android build and does not run in Expo Go. iOS is not a supported release target.

For Windows development, use Node.js 22.13 or newer, JDK 17, Android SDK 36, and a short checkout path:

```powershell
git clone https://github.com/Hatsunama/Caption-Studio.git C:\caption_studio\source
cd C:\caption_studio\source
npm ci
npm run android
```

For an installed development build:

```powershell
adb reverse tcp:8081 tcp:8081
npx expo start --localhost
```

Run the source checks with:

```powershell
npm run verify:product-contract
npm run test:logic
npx tsc --noEmit
npm run lint
```

Production builds use the [unsigned GitHub build workflow](docs/unsigned-local-release-build.md), followed by [local signing](docs/local-release-signing.md) with separate Solana APK and Google Play upload keys. Keep private keys, passwords, and recovery material outside the repository and GitHub Actions. Verify the exact signed artifacts in their intended runtime before publication.

Release records identify the source commit, stamped version, artifact hashes, and signing certificates. Source package versions alone do not identify a published build. See the [Play submission checklist](play-store/submission-checklist.md) and [Data Safety documentation](play-store/data-safety-notes.md) for submission requirements.

Report security concerns using [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE). Third-party libraries, fonts, and downloaded models retain their respective licenses. Font licenses are preserved in [assets/fonts/licenses](assets/fonts/licenses); imported fonts must be licensed for your intended use.
