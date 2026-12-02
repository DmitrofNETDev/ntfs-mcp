#Requires -RunAsAdministrator
<#
Installs or updates the NtfsMcpIndex Windows service (LocalSystem, delayed automatic start).
Normally started by install.ps1 through a UAC prompt; you can also run it yourself in an elevated PowerShell.

The service reads each NTFS volume's Master File Table directly, so every file on every NTFS drive is in the
index within seconds. It only answers read-only queries over a local pipe that admits SYSTEM, Administrators and
the user(s) named below. All file changes happen in the MCP server under the user's own account.

Security: code that runs as SYSTEM must not be writable by normal users. The service code is copied to
"C:\Program Files\ntfs-mcp" (admins only), and the Python that runs it must live in an admin-only folder too
(e.g. C:\Program Files\Python3xx). A per-user Python is refused, because it would let any program running as
that user take over the SYSTEM account.
#>
param(
    [string]$Python = '',
    [string]$User = "$env:USERDOMAIN\$env:USERNAME",
    [string]$SourceDir = $PSScriptRoot,
    [string]$InstallDir = "$env:ProgramFiles\ntfs-mcp",
    [string]$DataDir = "$env:ProgramData\ntfs-mcp",
    [switch]$Quiet
)
$ErrorActionPreference = 'Stop'
$Name = 'NtfsMcpIndex'

function Test-AdminOnlyFolder([string]$dir) {
    # true when no non-admin principal may write to $dir
    $weak = @('S-1-1-0', 'S-1-5-11', 'S-1-5-32-545', 'S-1-5-4', 'S-1-3-4')   # Everyone, Auth. Users, Users, Interactive, Owner Rights
    foreach ($ace in (Get-Acl -LiteralPath $dir).Access) {
        if ($ace.AccessControlType -ne 'Allow') { continue }
        $r = $ace.FileSystemRights.ToString()
        if ($r -notmatch 'FullControl|Modify|Write|CreateFiles|AppendData|ChangePermissions|TakeOwnership') { continue }
        try { $sid = $ace.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { $sid = '' }
        if ($weak -contains $sid -or $sid -like 'S-1-5-21-*') { return $false }
    }
    return $true
}

function Find-SafePython {
    $cands = @()
    if ($Python) { $cands += $Python }
    foreach ($d in (Get-ChildItem "$env:ProgramFiles\Python3*" -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending)) {
        $cands += (Join-Path $d.FullName 'python.exe')
    }
    foreach ($c in $cands) {
        if (-not (Test-Path -LiteralPath $c)) { continue }
        $ok = & $c -I -c "import sys; print(sys.version_info >= (3, 9))" 2>$null
        if ($ok -ne 'True') { continue }
        if (Test-AdminOnlyFolder (Split-Path $c)) { return $c }
        Write-Host "  $c is in a folder normal users can write to; not using it for a SYSTEM service"
    }
    return $null
}

$py = Find-SafePython
if (-not $py -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Host 'Installing Python for all users (needed to run the service safely)...'
    & winget install --id Python.Python.3.13 -e --scope machine --silent --accept-package-agreements --accept-source-agreements | Out-Host
    $py = Find-SafePython
}
if (-not $py) {
    throw 'No Python 3.9+ in an admin-only folder (C:\Program Files\Python3xx). Install Python "for all users" and run this again, or keep using the per-user indexer (no service needed).'
}
Write-Host "python  $py"

$sid = (New-Object System.Security.Principal.NTAccount($User)).Translate([System.Security.Principal.SecurityIdentifier]).Value
Write-Host "user    $User ($sid)"

$svc = Get-Service $Name -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -ne 'Stopped') {
    Stop-Service $Name -Force
    (Get-Service $Name).WaitForStatus('Stopped', '00:01:30')
}

# code: admin-only copy
New-Item -ItemType Directory -Force $InstallDir | Out-Null
Remove-Item -Recurse -Force (Join-Path $InstallDir 'ntfsindex') -ErrorAction SilentlyContinue
Copy-Item -Recurse (Join-Path $SourceDir 'ntfsindex') $InstallDir
Copy-Item (Join-Path $SourceDir 'ntfs_service.py') $InstallDir -Force
Copy-Item (Join-Path $SourceDir 'mcp_server.py') $InstallDir -Force    # for tools that run the MCP server as SYSTEM
Get-ChildItem $InstallDir -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
& icacls $InstallDir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-32-545:(OI)(CI)RX' /Q | Out-Null

# data: SYSTEM + admins full, the user may read (snapshots and log)
New-Item -ItemType Directory -Force $DataDir | Out-Null
& icacls $DataDir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' "*${sid}:(OI)(CI)RX" /Q | Out-Null
$cfgPath = Join-Path $DataDir 'config.json'
$cfg = [pscustomobject]@{}
if (Test-Path $cfgPath) { try { $cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json } catch { $cfg = [pscustomobject]@{} } }
if (-not $cfg.PSObject.Properties['allow_sid'] -or -not $cfg.allow_sid) {
    $cfg | Add-Member -NotePropertyName allow_sid -NotePropertyValue $sid -Force
} elseif ($cfg.allow_sid -ne $sid) {
    # another user installed it before: allow both
    $others = @()
    if ($cfg.PSObject.Properties['allow_sids']) { $others = @($cfg.allow_sids) }
    if ($others -notcontains $sid) { $others += $sid }
    $cfg | Add-Member -NotePropertyName allow_sids -NotePropertyValue $others -Force
}
if (-not $cfg.PSObject.Properties['volumes']) { $cfg | Add-Member -NotePropertyName volumes -NotePropertyValue 'auto' }
[IO.File]::WriteAllText($cfgPath, ($cfg | ConvertTo-Json -Depth 5), (New-Object Text.UTF8Encoding($false)))

# service
$bin = "`"$py`" -I -B `"$InstallDir\ntfs_service.py`" --service"
if ($svc) {
    & sc.exe config $Name binPath= $bin start= delayed-auto obj= LocalSystem | Out-Null
} else {
    New-Service -Name $Name -BinaryPathName $bin -DisplayName 'NTFS MCP Index' -StartupType Automatic `
        -Description 'In-memory NTFS file index (MFT + USN journal) for the ntfs MCP server (Claude).' | Out-Null
    & sc.exe config $Name start= delayed-auto | Out-Null
}
& sc.exe failure $Name reset= 86400 actions= restart/5000/restart/10000/restart/60000 | Out-Null
& sc.exe sidtype $Name unrestricted | Out-Null
Start-Service $Name
$deadline = (Get-Date).AddSeconds(30)
while ((Get-Date) -lt $deadline -and -not (Test-Path '\\.\pipe\ntfs-mcp')) { Start-Sleep -Milliseconds 500 }
Get-Service $Name | Format-Table Name, Status, StartType -AutoSize | Out-Host
Write-Host "log: $DataDir\service.log"
if (-not $Quiet) { Get-Content (Join-Path $DataDir 'service.log') -Tail 8 -ErrorAction SilentlyContinue }
