<#
ntfs-mcp installer: instant file search and file tools for Claude on Windows.

One command (PowerShell, no admin needed):
    irm https://raw.githubusercontent.com/DmitrofNETDev/ntfs-mcp/main/install.ps1 | iex

or, from a downloaded copy:
    powershell -ExecutionPolicy Bypass -File install.ps1

What it does:
  1. finds Python 3.9+ (installs it for you with winget if there is none);
  2. puts ntfs-mcp in %LOCALAPPDATA%\Programs\ntfs-mcp (or uses this folder when run from a copy of the code);
  3. offers the optional system service (one Windows admin prompt): every file on every NTFS drive, indexed in
     seconds. Say no, or have no admin rights, and a per-user indexer is used instead: no admin, indexes the
     files your account can open, starts when you sign in;
  4. registers the "ntfs" MCP server with Claude Code (and Claude Desktop, if installed);
  5. checks that everything works.

Options: -Service (install the service without asking), -NoService (never ask), -NoDesktop (leave Claude Desktop
alone), -Ref <branch or tag> (version to download), -Repo <owner/name>.
#>
param(
    [switch]$Service,
    [switch]$NoService,
    [switch]$NoDesktop,
    [string]$Repo = 'DmitrofNETDev/ntfs-mcp',
    [string]$Ref = 'main'
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Say([string]$m, [string]$c = 'Gray') { Write-Host $m -ForegroundColor $c }
function Step([string]$m) { Write-Host ''; Write-Host "==> $m" -ForegroundColor Cyan }
function Fail([string]$m) {
    Write-Host ''
    Write-Host "Setup stopped: $m" -ForegroundColor Red
    # irm | iex runs inside the caller's PowerShell: throw instead of exit so the window stays open
    throw "ntfs-mcp setup failed"
}

Say 'ntfs-mcp setup' 'White'
if ($env:OS -ne 'Windows_NT') { Fail 'ntfs-mcp runs on Windows only.' }

# ---- 1. Python ------------------------------------------------------------------------------------
function Test-Python([string]$exe, [string[]]$pre = @()) {
    try {
        $out = & $exe @pre -I -c "import sys; print(sys.version_info >= (3, 9), sys.executable)" 2>$null
    } catch { return $null }
    if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
    $parts = "$out".Trim() -split ' ', 2
    if ($parts[0] -ne 'True') { return $null }
    return $parts[1]
}

function Find-Python {
    $found = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $p = Test-Python 'py' @('-3'); if ($p) { $found += $p }
    }
    foreach ($n in 'python', 'python3') {
        $c = Get-Command $n -ErrorAction SilentlyContinue
        if ($c) { $p = Test-Python $c.Source; if ($p) { $found += $p } }
    }
    $dirs = @()
    $dirs += Get-ChildItem "$env:ProgramFiles\Python3*" -Directory -ErrorAction SilentlyContinue
    $dirs += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*" -Directory -ErrorAction SilentlyContinue
    foreach ($d in ($dirs | Sort-Object Name -Descending)) {
        $p = Test-Python (Join-Path $d.FullName 'python.exe'); if ($p) { $found += $p }
    }
    # prefer a regular install over the Microsoft Store one (its files and registry writes are sandboxed)
    $regular = $found | Where-Object { $_ -notmatch '\\WindowsApps\\' } | Select-Object -First 1
    if ($regular) { return $regular }
    return ($found | Select-Object -First 1)
}

Step 'Looking for Python'
$py = Find-Python
if (-not $py) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Say 'Python not found; installing Python 3.13 for your account with winget (about a minute)...'
        & winget install --id Python.Python.3.13 -e --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + [Environment]::GetEnvironmentVariable('Path', 'Machine')
        $py = Find-Python
    }
    if (-not $py) {
        Fail 'Python 3.9 or newer is needed. Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this command again.'
    }
}
if ($py -match '\\WindowsApps\\') {
    Say "Using the Microsoft Store Python ($py). If something misbehaves, install Python from python.org and rerun." 'Yellow'
}
Say "Python: $py"

# ---- 2. code --------------------------------------------------------------------------------------
Step 'Getting ntfs-mcp'
$here = $PSScriptRoot
if ($here -and (Test-Path (Join-Path $here 'ntfsindex\__init__.py'))) {
    $dir = $here
    Say "Using this copy: $dir"
} else {
    $dir = Join-Path $env:LOCALAPPDATA 'Programs\ntfs-mcp'
    $tmp = Join-Path $env:TEMP ("ntfs-mcp-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force $tmp | Out-Null
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $zip = Join-Path $tmp 'src.zip'
        $url = "https://github.com/$Repo/archive/$Ref.zip"
        Say "Downloading $url"
        Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
        Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
        $src = Get-ChildItem $tmp -Directory | Where-Object { Test-Path (Join-Path $_.FullName 'ntfsindex\__init__.py') } | Select-Object -First 1
        if (-not $src) { Fail "the download from $url does not contain ntfs-mcp" }
        if (Test-Path (Join-Path $dir 'mcp_server.py')) {
            & $py -I -B (Join-Path $dir 'mcp_server.py') --stop 2>$null | Out-Null    # let the old indexer go
        }
        New-Item -ItemType Directory -Force $dir | Out-Null
        Remove-Item -Recurse -Force (Join-Path $dir 'ntfsindex') -ErrorAction SilentlyContinue
        Copy-Item -Recurse -Force (Join-Path $src.FullName '*') $dir
        Say "Installed to $dir"
    } finally {
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    }
}
$server = Join-Path $dir 'mcp_server.py'
$ver = & $py -I -B $server --version
Say "Version: $ver"

# ---- 3. optional system service -------------------------------------------------------------------
$svc = Get-Service NtfsMcpIndex -ErrorAction SilentlyContinue
$wantService = $false
if ($Service) { $wantService = $true }
elseif (-not $NoService) {
    Step 'Optional: system service'
    if ($svc) {
        Say 'The NtfsMcpIndex service is installed; it will be updated to this version (one admin prompt).'
        $wantService = $true
    } else {
        Say 'With the service, every file on every NTFS drive is indexed in seconds (it reads the drive index directly).'
        Say 'Without it, ntfs-mcp still works: it indexes the files your account can open, without admin rights.'
        $ans = Read-Host 'Install the service? Windows will ask for admin permission. [Y/n]'
        $wantService = ($ans -eq '' -or $ans -match '^(y|yes)$')
    }
}
$serviceOk = $false
if ($wantService) {
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $q = { param($s) '"' + ($s -replace '"', '') + '"' }
    $elevArgs = '-NoProfile -ExecutionPolicy Bypass -File ' + (& $q (Join-Path $dir 'install-service.ps1')) +
                ' -User ' + (& $q $me) + ' -SourceDir ' + (& $q $dir) + ' -Quiet'
    try {
        $p = Start-Process powershell.exe -Verb RunAs -ArgumentList $elevArgs -Wait -PassThru
        $serviceOk = ($p.ExitCode -eq 0) -and ((Get-Service NtfsMcpIndex -ErrorAction SilentlyContinue).Status -eq 'Running')
    } catch {
        Say 'Admin permission was not given.' 'Yellow'
    }
    if ($serviceOk) { Say 'System service installed and running.' 'Green' }
    else { Say 'The service was not installed; using the per-user indexer instead (that works too).' 'Yellow' }
}

# ---- 4. register with Claude + per-user indexer ---------------------------------------------------
Step 'Connecting to Claude'
$inst = @('-I', '-B', $server, '--install')
if ($NoDesktop) { $inst += '--no-desktop' }
& $py @inst
if ($LASTEXITCODE -ne 0) { Fail 'registration failed (see above).' }

# ---- 5. check ----------------------------------------------------------------------------------------
Step 'Checking'
Start-Sleep -Seconds 2
& $py -I -B $server --doctor
Write-Host ''
Say 'ntfs-mcp is ready. Restart Claude Code (or start a new session), then try:' 'Green'
Say '   "find the 10 biggest files on my PC"   or   "what changed in my Downloads folder today?"' 'White'
Say "To remove it later: powershell -ExecutionPolicy Bypass -File `"$dir\uninstall.ps1`""
