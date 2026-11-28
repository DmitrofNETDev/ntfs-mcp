#Requires -RunAsAdministrator
<#
Installs the NtfsMcpIndex Windows service (LocalSystem, automatic start).

The service code is copied to "C:\Program Files\ntfs-mcp" (writable by admins only), because code
that runs as SYSTEM must never live in a user-writable folder. Data (config, snapshots, log) goes
to C:\ProgramData\ntfs-mcp, locked to SYSTEM + Administrators with read access for the user.
The query pipe \\.\pipe\ntfs-mcp only admits SYSTEM, Administrators and that one user.

Re-run after changing the service code to update it.
#>
param(
    [string]$Python = "$env:ProgramFiles\Python315\python.exe",
    [string]$User = "$env:USERDOMAIN\$env:USERNAME",
    [string]$InstallDir = "$env:ProgramFiles\ntfs-mcp",
    [string]$DataDir = "$env:ProgramData\ntfs-mcp"
)
$ErrorActionPreference = 'Stop'
$Name = 'NtfsMcpIndex'
$src = $PSScriptRoot

if (-not (Test-Path $Python)) { throw "Python not found at $Python (pass -Python)" }
$sid = (New-Object System.Security.Principal.NTAccount($User)).Translate([System.Security.Principal.SecurityIdentifier]).Value
Write-Host "user $User ($sid)"

$svc = Get-Service $Name -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -ne 'Stopped') { Stop-Service $Name -Force; (Get-Service $Name).WaitForStatus('Stopped', '00:01:30') }

# code
New-Item -ItemType Directory -Force $InstallDir | Out-Null
Remove-Item -Recurse -Force (Join-Path $InstallDir 'ntfsindex') -ErrorAction SilentlyContinue
Copy-Item -Recurse (Join-Path $src 'ntfsindex') $InstallDir
Copy-Item (Join-Path $src 'ntfs_service.py') $InstallDir -Force
Copy-Item (Join-Path $src 'mcp_server.py') $InstallDir -Force   # the hub PC agent (SYSTEM) runs this copy, never the D:\Dev one
Get-ChildItem $InstallDir -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
& icacls $InstallDir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' "*${sid}:(OI)(CI)RX" '*S-1-5-32-545:(OI)(CI)RX' /Q | Out-Null

# data
New-Item -ItemType Directory -Force $DataDir | Out-Null
& icacls $DataDir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' "*${sid}:(OI)(CI)RX" /Q | Out-Null
$cfgPath = Join-Path $DataDir 'config.json'
$cfg = if (Test-Path $cfgPath) { Get-Content $cfgPath -Raw | ConvertFrom-Json } else { [pscustomobject]@{} }
$cfg | Add-Member -NotePropertyName allow_sid -NotePropertyValue $sid -Force
if (-not $cfg.PSObject.Properties['volumes']) { $cfg | Add-Member -NotePropertyName volumes -NotePropertyValue 'auto' }
[IO.File]::WriteAllText($cfgPath, ($cfg | ConvertTo-Json), (New-Object Text.UTF8Encoding($false)))

# service
$bin = "`"$Python`" -I -B `"$InstallDir\ntfs_service.py`" --service"
if ($svc) {
    & sc.exe config $Name binPath= $bin start= delayed-auto obj= LocalSystem | Out-Null
} else {
    New-Service -Name $Name -BinaryPathName $bin -DisplayName 'NTFS MCP Index' -StartupType Automatic `
        -Description 'In-memory NTFS file index (MFT + USN journal) for the ntfs MCP server.' | Out-Null
    & sc.exe config $Name start= delayed-auto | Out-Null
}
& sc.exe failure $Name reset= 86400 actions= restart/5000/restart/10000/restart/60000 | Out-Null
& sc.exe sidtype $Name unrestricted | Out-Null
Start-Service $Name
Start-Sleep 3
Get-Service $Name | Format-Table Name, Status, StartType -AutoSize
Write-Host "log: $DataDir\service.log"
Get-Content (Join-Path $DataDir 'service.log') -Tail 10 -ErrorAction SilentlyContinue
