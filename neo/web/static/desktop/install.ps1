# Neo desktop installer for Windows (x64).
#
#   irm https://<your server>/static/desktop/install.ps1 | iex
#
# The server fills __NEO_SERVER__ with its own origin when it serves this file
# (neo/web/routes/desktop_install.py); $env:NEO_SERVER overrides.
#
# Installs Neo into %LOCALAPPDATA%\Programs\Neo — or updates a pre-0.7.0
# install in %LOCALAPPDATA%\Programs\Echo in place (no admin rights needed),
# installs Google Chrome if the machine doesn't have one (also per-user, no
# admin prompt), adds a Start Menu shortcut, and launches it. The app keeps
# itself up to date from the same server afterwards.
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 redraws Invoke-WebRequest's progress bar for every
# chunk, which throttles a download to a crawl: on a slow VM the Neo package
# came down at ~25 KB/s (14.5 MB in 10 min) while the same box fetched it in
# 6.5 s with progress off. Off for the whole script.
$ProgressPreference = 'SilentlyContinue'

$server = if ($env:NEO_SERVER) { $env:NEO_SERVER } else { '__NEO_SERVER__' }
if ($server -notmatch '^https?://') {
  throw 'Run the install command shown in your app (it names your server), or set $env:NEO_SERVER.'
}
$server = $server.TrimEnd('/')
$base = "$server/static/desktop"
$programs = Join-Path $env:LOCALAPPDATA 'Programs'
# An existing pre-0.7.0 install keeps its folder and exe name (its shortcuts
# and uninstall entry point there); otherwise Neo\Neo.exe. Never both: they
# would share ~/.neo-desktop (or ~/.echo-desktop) and its Chrome profile.
# Other programs are called Echo too, so the folder must hold our app's code.
$legacy = Join-Path $programs 'Echo'
$isOurs = (Test-Path (Join-Path $legacy 'Echo.exe')) -and
  (Test-Path (Join-Path $legacy 'resources\app\bridge.js'))
if ($isOurs) {
  $dest = $legacy; $exeName = 'Echo.exe'; $lnkName = 'Echo.lnk'
} else {
  $dest = Join-Path $programs 'Neo'; $exeName = 'Neo.exe'; $lnkName = 'Neo.lnk'
}
$tgz = Join-Path $env:TEMP 'Neo-windows-x64.tgz'

# ---- Google Chrome ---------------------------------------------------------
# The bridge IS a Chrome; a fresh Windows box has none, and "install Chrome
# yourself" is not an install step a normal person should be handed. Run
# WITHOUT elevation, Google's standalone installer puts Chrome in
# %LOCALAPPDATA%\Google\Chrome\Application, which is where Neo looks.
#
# The URL MUST carry Google's install tag (appguid=Chrome, needsadmin=false).
# The bare chrome/install/ ChromeStandaloneSetup64.exe URL is
# untagged: it installs only GoogleUpdater, exits 0, and leaves no chrome.exe
# (updater.log: "updater.exe --silent --install" with no app).
function Find-Chrome {
  $paths = @(
    (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'),
    (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe'),
    (Join-Path $env:LOCALAPPDATA 'Google\Chrome\Application\chrome.exe')
  )
  foreach ($p in $paths) { if ($p -and (Test-Path $p)) { return $p } }
  return $null
}

if (Find-Chrome) {
  Write-Host 'Google Chrome: already installed.'
} else {
  # PROCESSOR_ARCHITEW6432 is set only inside an emulated process and holds
  # the NATIVE architecture, so this is right on an ARM64 machine too.
  $native = $env:PROCESSOR_ARCHITEW6432
  if (-not $native) { $native = $env:PROCESSOR_ARCHITECTURE }
  if ($native -eq 'ARM64') {
    $chromeUrl = 'https://dl.google.com/tag/s/appguid%3D%7B8A69D345-D564-463C-AFF1-A69D9E530F96%7D%26iid%3D%7B00000000-0000-0000-0000-000000000000%7D%26lang%3Den%26browser%3D3%26usagestats%3D0%26appname%3DGoogle%2520Chrome%26needsadmin%3Dfalse/update2/installers/ChromeStandaloneSetupArm64.exe'
  } else {
    $chromeUrl = 'https://dl.google.com/tag/s/appguid%3D%7B8A69D345-D564-463C-AFF1-A69D9E530F96%7D%26iid%3D%7B00000000-0000-0000-0000-000000000000%7D%26lang%3Den%26browser%3D3%26usagestats%3D0%26appname%3DGoogle%2520Chrome%26needsadmin%3Dfalse/update2/installers/ChromeStandaloneSetup64.exe'
  }
  $chromeExe = Join-Path $env:TEMP 'NeoChromeSetup.exe'
  Write-Host 'Google Chrome is not installed. Downloading it (about 170 MB)...'
  try {
    Invoke-WebRequest $chromeUrl -OutFile $chromeExe
    Write-Host 'Installing Google Chrome (this takes a minute)...'
    Start-Process -FilePath $chromeExe -ArgumentList '/silent', '/install' -Wait
    Remove-Item $chromeExe -ErrorAction SilentlyContinue
    # chrome.exe can land a few seconds after the setup process exits.
    for ($i = 0; $i -lt 30 -and -not (Find-Chrome); $i++) { Start-Sleep -Seconds 2 }
    if (Find-Chrome) {
      Write-Host 'Google Chrome installed.'
    } else {
      Write-Warning 'Chrome install finished but chrome.exe was not found. Neo will try again on launch.'
    }
  } catch {
    Write-Warning "Could not install Chrome automatically: $($_.Exception.Message)"
    Write-Warning 'Neo will try again when it launches.'
  }
}

# ---- Neo -------------------------------------------------------------------
Write-Host 'Downloading Neo (Windows x64)...'
# The first time anyone asks, the server itself may still be getting the app:
# it answers 503 and this waits (up to an hour), or 424 when that failed.
$giveUp = (Get-Date).AddHours(1)
while ($true) {
  try {
    Invoke-WebRequest "$base/Neo-windows-x64.tgz" -OutFile $tgz -UseBasicParsing
    break
  } catch {
    $code = 0
    if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
    if ($code -eq 503 -and (Get-Date) -lt $giveUp) {
      Write-Host 'The server is still downloading the app. Waiting...'
      Start-Sleep -Seconds 10
      continue
    }
    if ($code -eq 424 -or $code -eq 503) {
      throw 'The server could not download the app. Try again in a few minutes.'
    }
    # A server that has not republished since 0.7.0 only has the Echo-* name.
    Invoke-WebRequest "$base/Echo-windows-x64.tgz" -OutFile $tgz -UseBasicParsing
    break
  }
}

# Close a running copy so its files unlock. Echo.exe only when it is our own
# pre-0.7.0 install: on any other PC that is somebody else's program.
$running = @(Get-Process -Name 'Neo' -ErrorAction SilentlyContinue)
if ($isOurs) {
  $running += @(Get-Process -Name 'Echo' -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -eq (Join-Path $legacy 'Echo.exe') })
}
$running | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500

Write-Host "Installing to $dest..."
$stage = Join-Path $env:TEMP ('neo-stage-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $stage | Out-Null
# tar.exe (bsdtar) ships with Windows 10 1803+; the archive holds one Neo (or Echo) dir.
tar -xzf $tgz -C $stage
$new = $null; $got = $null
foreach ($n in @('Neo', 'Echo')) {
  if (Test-Path (Join-Path $stage "$n\$n.exe")) { $new = Join-Path $stage $n; $got = "$n.exe"; break }
}
if (-not $new) { throw 'extract failed: no Neo.exe or Echo.exe in the download' }
if ($exeName -ne $got) { Rename-Item (Join-Path $new $got) $exeName }
# Carry an uninstaller the .exe installer wrote, so its Add/Remove entry works.
foreach ($u in @('Uninstall Echo.exe', 'Uninstall Neo.exe')) {
  $from = Join-Path $dest $u
  if (Test-Path $from) { Copy-Item $from (Join-Path $new $u) -ErrorAction SilentlyContinue }
}
if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
New-Item -ItemType Directory -Force -Path $programs | Out-Null
Move-Item $new $dest
Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue
Remove-Item $tgz -ErrorAction SilentlyContinue

# Start Menu shortcut so it's findable + pinnable.
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut((Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\$lnkName"))
$lnk.TargetPath = Join-Path $dest $exeName
$lnk.WorkingDirectory = $dest
$lnk.Save()

# Point the app at THIS server (desktop/server.js reads serverBase first).
# Always, not only when missing: running this server's installer is the
# person saying which server the device belongs to. Switching
# servers drops the old server's bridge token — that server's credential
# must not be presented to this one; the app pairs again on launch.
# Same rule as desktop/config.js resolveConfigDir: .neo-desktop, unless only
# an install from before the rename exists (.echo-desktop), kept where it is.
$confDir = Join-Path $env:USERPROFILE '.neo-desktop'
$legacyConfDir = Join-Path $env:USERPROFILE '.echo-desktop'
if (-not (Test-Path $confDir) -and (Test-Path $legacyConfDir)) { $confDir = $legacyConfDir }
$conf = Join-Path $confDir 'config.json'
New-Item -ItemType Directory -Force -Path $confDir | Out-Null
$cfg = $null
if (Test-Path $conf) { try { $cfg = Get-Content $conf -Raw | ConvertFrom-Json } catch { $cfg = $null } }
if (-not $cfg) { $cfg = [pscustomobject]@{} }
$old = "$($cfg.serverBase)".TrimEnd('/')
if ($old -ne $server) {
  if ($cfg.PSObject.Properties['secret']) { $cfg.PSObject.Properties.Remove('secret') }
  $cfg | Add-Member -NotePropertyName serverBase -NotePropertyValue $server -Force
  $cfg | ConvertTo-Json | Set-Content -Path $conf -Encoding UTF8
  if ($old) { Write-Host "This device was set to $old; it now uses $server." }
}

Write-Host 'Launching Neo...'
Start-Process (Join-Path $dest $exeName)
Write-Host "Done - Neo ($server) is installed and keeps itself up to date automatically."
